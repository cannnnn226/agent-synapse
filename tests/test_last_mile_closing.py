"""遗留专项一次收口回归套件（隔离 HOME 与通知 sink，零焦点打扰、零剪贴板改动、零真实宿主配置写入）。

覆盖：
1. App 回传残文：普通用户未显式传 returnVia/wakeMode 时的默认无残文路径（原请求等待直返 + 未等待异步完成优先 bound_session 原子通道 + 共享 GUI 编辑器写前安全退避并提醒）、并发单次返回、离线恢复待取、显式 wake / 历史任务兼容及不支持组合拒绝；
2. Antigravity 真冷启动和定位：noFlash 下冷启抢前台（无论 ok 真假）必停且禁止重发、Inspector --pid 宿主身份强校验、隔离真实 macOS AppKit 宿主从进程不存在开始隐藏冷启 + 无抬窗侧栏切会话 + 单次精确投递（零夺焦）；
3. 禁用与 MCP 接入：全量 8 宿主（agy/codex/claude/zcode/opencode/gemini/cursor/windsurf）真实配置格式、JSONC/TOML 注释与既有配置保留、禁用仅路由 vs 禁用并安全移除 MCP（保留 Skill）、仅移除 MCP、全量 apply 不静默复活禁用项、重启用尊重意图、无归属/用户改写/同名自定义/共享配置/损坏配置/并发修改/写入失败回滚与备份恢复保护，以及 zcode-plan 工具描述收敛与启动恢复去重。
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from synapse import (
    adapters,
    bound_session,
    bus,
    cli,
    config as cfg_mod,
    conversations as conv_mod,
    integrate,
    mcp_server,
    protocol,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DIST_GUI_BIN = REPO_ROOT / "dist" / "synapse-gui"


def _write_agy_transcript(brain_dir: Path, session_id: str, rows: list[dict[str, Any]]) -> Path:
    tpath = brain_dir / session_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    with tpath.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return tpath


def _append_agy_row(tpath: Path, row: dict[str, Any]) -> None:
    with tpath.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


class TestLastMileClosing(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="synapse-lastmile-")
        self.root = Path(self._td.name)
        self.fake_home = self.root / "home"
        self.fake_home.mkdir(mode=0o700, parents=True)
        self.syn_home = self.fake_home / ".agent-synapse"
        self.syn_home.mkdir(mode=0o700, parents=True)
        self.brain = self.root / "agy-brain"
        self.codex_home = self.root / "codex-home"
        self.codex_home.mkdir(parents=True)
        self.zcode_db = self.root / "zcode" / "db.sqlite"
        self.zcode_db.parent.mkdir(parents=True)
        self.notify_sink = self.root / "notify-sink.jsonl"

        self.caller_session = "019f0001-0000-7000-8000-000000000d53"
        self.caller_spec = f"codex:{self.caller_session}"
        self.target_session = "ee000002-0000-4000-8000-000000000336"
        self.target_spec = f"agy:{self.target_session}"

        # 初始化 Codex rollout + session_index.jsonl
        rollout = self.codex_home / "sessions" / f"rollout-{self.caller_session}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": self.caller_session}}) + "\n",
            encoding="utf-8",
        )
        db = sqlite3.connect(self.codex_home / "state_5.sqlite")
        db.execute("create table if not exists threads (id text primary key, rollout_path text)")
        db.execute("insert or replace into threads values (?, ?)", (self.caller_session, str(rollout)))
        db.commit()
        db.close()
        (self.codex_home / "session_index.jsonl").write_text(
            json.dumps({"id": self.caller_session, "thread_name": "CodexCallerSession"}) + "\n",
            encoding="utf-8",
        )

        # 初始化 AGY transcript
        self.tpath = _write_agy_transcript(
            self.brain,
            self.target_session,
            [
                {
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "status": "DONE",
                    "content": "<USER_REQUEST>\ninit\n</USER_REQUEST>",
                },
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "status": "DONE",
                    "content": "ready",
                },
            ],
        )

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.fake_home),
                "SYNAPSE_HOME": str(self.syn_home),
                "AGY_BRAIN_DIR": str(self.brain),
                "CODEX_HOME": str(self.codex_home),
                "ZCODE_DB_PATH": str(self.zcode_db),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
                "SYNAPSE_SETTLE_SECONDS": "0.04",
                "SYNAPSE_RECEIPT_TIMEOUT": "0.12",
                "SYNAPSE_NOTIFICATION_SINK": str(self.notify_sink),
                "OPENCODE_CONFIG": "",
                "CODEX_THREAD_ID": "",
                "ANTIGRAVITY_CONVERSATION_ID": "",
                "ZCODE_SESSION_ID": "",
                "CLAUDE_SESSION_ID": "",
            },
            clear=False,
        )
        self._env_patch.start()

        cfg = cfg_mod.default_config()
        cfg["agentWakeModes"]["codex"] = "app"
        cfg["agentWakeModes"]["agy"] = "app"
        cfg["agentApps"]["codex"] = "ChatGPT"
        cfg["agentApps"]["agy"] = "Antigravity"
        cfg_mod.save_config(cfg)

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._td.cleanup()

    # ==================================================================
    # Item 1: 默认无残文返回、并发单次返回、未等待异步安全退避与 bound_session 原子优先
    # ==================================================================
    def test_item1_default_omitted_return_via_waiting_app_zero_residue_and_single_winner(self) -> None:
        """普通用户未传 returnVia/wakeMode 时，原请求调用 result(waitSeconds) 零输入框接触返回终答，且并发仅单次赢家。"""
        step_box = [10]

        def fake_send_only_target(desc: dict[str, Any], text: str) -> dict[str, Any]:
            if desc.get("targetAgent") == "agy" or desc.get("callerAgent") == "agy":
                st = step_box[0]
                step_box[0] += 1
                _append_agy_row(
                    self.tpath,
                    {
                        "step_index": st,
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "status": "DONE",
                        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
                    },
                )
                return {
                    "status": "woken",
                    "wakeChannel": "app_bg_skylight",
                    "deliveryState": "delivered_verified",
                    "receiptVerified": True,
                    "receiptDetail": "authoritative_session_event_verified",
                    "receiptAnchor": st,
                    "submitObserved": True,
                    "autoResendAllowed": False,
                }
            raise AssertionError(f"发起端输入框绝不可被触碰: {desc}")

        # 省略 returnVia 和 wakeMode（模拟普通用户默认调用 MCP synapse_prepare）
        p_resp = mcp_server.handle_rpc_message({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "synapse_prepare",
                "arguments": {
                    "from": self.caller_spec,
                    "to": self.target_spec,
                    "prompt": "默认无残文测试指令",
                    "newConversation": True,
                },
            },
        })
        self.assertFalse(p_resp["result"]["isError"], p_resp)
        prep = json.loads(p_resp["result"]["content"][0]["text"])
        self.assertEqual(prep["returnVia"], "auto")
        task_id = prep["task"]
        self.assertTrue(bus.load_task(task_id)["defaultNonAtomicSafe"])

        with mock.patch.object(adapters, "wake_caller", side_effect=fake_send_only_target):
            bus.send_message(self.target_spec, prep["marker"] + "默认无残文测试指令", caller_spec=self.caller_spec)
            # no_launch=True 让我们精确控速同时验证 watcher + 多并发 result(waitSeconds) 竞态绝不双回传
            conf = bus.confirm(task_id, caller_spec=self.caller_spec, no_launch=True)
        self.assertEqual(conf["status"], "watching")

        def delayed_reply_and_watch() -> None:
            time.sleep(0.08)
            _append_agy_row(
                self.tpath,
                {
                    "step_index": 25,
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "status": "DONE",
                    "content": "DEFAULT_AUTO_ZERO_RESIDUE_OK",
                },
            )
            # 并发跑 watch，验证已被 result(waitSeconds) 认领的任务绝不触发 wake_caller 写回共享输入框
            bus.watch(task_id, settle_map={"stop": 0.02, "error": 0.02, "interrupted": 0.02})

        results: list[dict[str, Any]] = []
        errors: list[Exception] = []
        lk = threading.Lock()

        def reader_worker() -> None:
            try:
                r = bus.result_of(task_id, caller_spec=self.caller_spec, wait_seconds=4.0)
                with lk:
                    results.append(r)
            except Exception as exc:
                with lk:
                    errors.append(exc)

        with (
            mock.patch.object(adapters, "wake_caller", side_effect=AssertionError("must_not_wake_composer")),
            mock.patch.object(adapters, "send_macos_notification", side_effect=AssertionError("must_not_notify")),
        ):
            readers = [threading.Thread(target=reader_worker) for _ in range(3)]
            w_thread = threading.Thread(target=delayed_reply_and_watch)
            for th in readers:
                th.start()
            time.sleep(0.02)
            w_thread.start()
            for th in readers:
                th.join(timeout=5)
            w_thread.join(timeout=5)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 3)
        self.assertTrue(all(r["text"] == "DEFAULT_AUTO_ZERO_RESIDUE_OK" for r in results))
        self.assertTrue(all(r["deliveryState"] == "returned_inline" and r["inlineReturned"] is True for r in results))
        # 严格单赢家：firstInlineReturn 仅 1 个调用为 True，对话时间线仅 1 条 task_inline_result 且 0 条 task_wake
        self.assertEqual(sum(1 for r in results if r.get("firstInlineReturn") is True), 1)
        conv = conv_mod.get_conversation(prep["conversationId"])
        self.assertEqual(len([m for m in conv["messages"] if m.get("kind") == "task_inline_result"]), 1)
        self.assertEqual(len([m for m in conv["messages"] if m.get("kind") == "task_wake"]), 0)
        self.assertFalse(self.notify_sink.exists())

    def test_item1_default_unawaited_prefers_bound_atomic_else_safe_backoff_with_notice(self) -> None:
        """未等待的默认任务：有原会话 bound_session 原子通道时直接零残文送达；仅共享 GUI 输入框时写前安全退避+发通知+保留可领结果，绝不假标已回。"""
        # 1) 发起方仅为非原子共享 GUI 编辑器（ChatGPT）：无人调用 result(waitSeconds) 时后台完成
        with mock.patch("sys.stdin", io.StringIO("异步无人等待默认单")):
            prep = cli.main(["prepare", "--from", self.caller_spec, "--to", self.target_spec])
        self.assertEqual(prep["returnVia"], "auto")
        tid = prep["task"]

        gui_cmds: list[list[str]] = []
        step_seq = [40]

        def fake_gui_run(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
            gui_cmds.append(list(cmd))
            if "--app" in cmd and cmd[cmd.index("--app") + 1] == "Antigravity":
                txt = cmd[cmd.index("--text") + 1]
                st_cur = step_seq[0]
                step_seq[0] += 2
                _append_agy_row(
                    self.tpath,
                    {
                        "step_index": st_cur,
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "status": "DONE",
                        "content": f"<USER_REQUEST>\n{txt}\n</USER_REQUEST>",
                    },
                )
                return subprocess.CompletedProcess(
                    cmd, 1, stdout=json.dumps({"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}), stderr=""
                )
            # 对发起端 ChatGPT：必须携带 --strict-atomic 并在写前退避（0 字符写入）
            self.assertIn("--strict-atomic", cmd)
            return subprocess.CompletedProcess(
                cmd, 1, stdout=json.dumps({"ok": False, "detail": "preflight_shared_editor_non_atomic_submit"}), stderr=""
            )

        with (
            mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"),
            mock.patch.object(adapters, "_run", side_effect=fake_gui_run),
            mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"),
        ):
            sent = bus.send_message(self.target_spec, prep["marker"] + "异步无人等待默认单", caller_spec=self.caller_spec)
            self.assertTrue(sent["receiptVerified"])
            bus.confirm(tid, caller_spec=self.caller_spec, no_launch=True)
            _append_agy_row(
                self.tpath,
                {
                    "step_index": 41,
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "status": "DONE",
                    "content": "ASYNC_CLAIMABLE_RESULT_1",
                },
            )
            bus.watch(tid, settle_map={"stop": 0.02, "error": 0.02, "interrupted": 0.02})

        st_unawaited = bus.load_task(tid)
        # 绝不能把无人等待的任务伪装成 returned_inline 或 woken！
        self.assertEqual(st_unawaited["status"], "not_queued")
        self.assertEqual(st_unawaited["deliveryState"], "deferred")
        self.assertEqual(st_unawaited["receiptDetail"], "preflight_shared_editor_non_atomic_submit")
        self.assertFalse(st_unawaited.get("inlineReturned", False))
        self.assertFalse(st_unawaited.get("receiptVerified", False))
        # 异步系统提醒必须已写入隔离 sink（未悄悄禁用提醒）
        self.assertTrue(self.notify_sink.is_file())
        sink_rows = [json.loads(line) for line in self.notify_sink.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertGreaterEqual(len(sink_rows), 1)
        # 结果完整保留可领取
        claimed = bus.result_of(tid, caller_spec=self.caller_spec)
        self.assertEqual(claimed["text"], "ASYNC_CLAIMABLE_RESULT_1")

        # 2) 当发起方具备已登记的 bound_session 原会话 HTTP 原子通道（如 opencode:<ses_id>）时：优先走无侵入原子通道送达（0 GUI/终端输入、0 残文）
        oc_session = "ses_lastmile001"
        oc_caller = f"opencode:{oc_session}"
        cfg_oc = cfg_mod.load_config()
        cfg_oc["agentWakeModes"]["opencode"] = "tui"
        cfg_oc["agentTerminals"]["opencode"] = "Wave"
        cfg_mod.save_config(cfg_oc)
        bound_msgs: list[dict[str, Any]] = []

        def fake_bound_api(route: str, body: Optional[dict[str, Any]] = None) -> Any:
            if route == f"session/{oc_session}":
                return {"id": oc_session, "projectID": "proj_1", "location": {"directory": "/tmp/p1"}}
            if route == f"session/{oc_session}/inbox":
                return []
            if route == f"session/{oc_session}/message":
                return list(bound_msgs)
            if route.startswith(f"session/{oc_session}/message/"):
                mid = route.rsplit("/", 1)[-1]
                return next((m for m in bound_msgs if m["id"] == mid), {})
            if route == f"session/{oc_session}/prompt" and isinstance(body, dict):
                ev = {
                    "id": body["id"],
                    "type": "user",
                    "sessionID": oc_session,
                    "text": body["text"],
                    "payload": {"text": body["text"]},
                }
                bound_msgs.append(ev)
                return ev
            raise RuntimeError(f"unexpected route {route}")

        with mock.patch.object(bound_session, "_make_http_api", return_value=fake_bound_api):
            cli.main([
                "bind-session",
                "--to",
                oc_caller,
                "--server-url",
                "http://127.0.0.1:43199",
                "--project",
                "proj_1",
                "--directory",
                "/tmp/p1",
            ])
            prep2 = bus.prepare(oc_caller, self.target_spec, "具备原子绑定通道的默认单")
            tid2 = prep2["task"]
            with (
                mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"),
                mock.patch.object(adapters, "_run", side_effect=fake_gui_run),
                mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"),
            ):
                bus.send_message(self.target_spec, prep2["marker"] + "具备原子绑定通道的默认单", caller_spec=oc_caller)
                bus.confirm(tid2, caller_spec=oc_caller, no_launch=True)
            _append_agy_row(
                self.tpath,
                {
                    "step_index": 51,
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "status": "DONE",
                    "content": "BOUND_ATOMIC_WAKE_OK",
                },
            )
            # 唤醒发起端时绝不调用 GUI bg-send，直接走 bound_session 原子实收
            with mock.patch.object(adapters, "_run", side_effect=AssertionError("must_not_call_gui_when_bound")):
                bus.watch(tid2, settle_map={"stop": 0.02, "error": 0.02, "interrupted": 0.02})
            st_bound = bus.status_of(tid2)
            self.assertEqual(st_bound["deliveryState"], "delivered_verified")
            self.assertTrue(st_bound["receiptVerified"])
            self.assertEqual(len(bound_msgs), 1)
            cli.main(["unbind-session", "--to", oc_caller])

    # ==================================================================
    # Item 2: 冷启动 noFlash 夺焦硬拦截、--pid 身份强校验与隔离真实 AppKit 宿主冷启动
    # ==================================================================
    def test_item2_cold_start_no_flash_focus_steal_aborts_even_when_launch_fails(self) -> None:
        """noFlash=True 时，只要冷启动观测到 focusStolen 或 activationObserved（即便 ok=False），立即停止且 autoResendAllowed=False。"""
        for launch_payload in (
            {
                "ok": False,
                "action": "launch-app",
                "detail": "launch_composer_timeout:preflight_session_not_matched",
                "app": "Antigravity",
                "pid": 88776,
                "launched": True,
                "alreadyRunning": False,
                "windowCount": 1,
                "composerReady": False,
                "expectedBundleId": "com.google.antigravity",
                "observedBundleId": "com.google.antigravity",
                "focusStolen": True,
                "activationObserved": True,
            },
            {
                "ok": True,
                "action": "launch-app",
                "detail": "launched_composer_ready",
                "app": "Antigravity",
                "pid": 88777,
                "launched": True,
                "alreadyRunning": False,
                "windowCount": 1,
                "composerReady": True,
                "expectedBundleId": "com.google.antigravity",
                "observedBundleId": "com.google.antigravity",
                "focusStolen": False,
                "activationObserved": True,
            },
        ):
            calls: list[list[str]] = []

            def fake_run(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
                calls.append(list(cmd))
                if cmd[1] == "bg-send" and len(calls) == 1:
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout=json.dumps({"ok": False, "detail": "app_not_running"}), stderr=""
                    )
                if cmd[1] == "launch-app":
                    return subprocess.CompletedProcess(
                        cmd, 0 if launch_payload["ok"] else 1, stdout=json.dumps(launch_payload), stderr=""
                    )
                raise AssertionError(f"夺焦后绝不允许继续执行第二次 bg-send: {cmd}")

            with (
                mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"),
                mock.patch.object(adapters, "_run", side_effect=fake_run),
                mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"),
            ):
                res = bus.send_message(
                    self.target_spec,
                    "noFlash 冷启夺焦拦截测试",
                    caller_spec=self.caller_spec,
                    no_flash=True,
                )
            self.assertEqual([c[1] for c in calls], ["bg-send", "launch-app"])
            self.assertEqual(res["status"], "deferred_no_flash")
            self.assertEqual(res["deliveryState"], "deferred")
            self.assertEqual(res["receiptDetail"], "cold_start_focus_stolen_no_flash")
            self.assertTrue(res["focusStolen"])
            self.assertFalse(res["autoResendAllowed"])

    def test_item2_native_inspector_rejects_wrong_pid_and_isolated_appkit_cold_start_zero_focus(self) -> None:
        """真实 dist/synapse-gui 验证：(1) --pid 指向非目标进程必须拒绝；(2) 独立编译 AppKit 宿主从零进程冷启不抢焦点。"""
        self.assertTrue(DIST_GUI_BIN.is_file(), f"缺少 {DIST_GUI_BIN}")

        # 1) --pid 传当前 Python 进程 PID 但 --app 传 Antigravity：必须拒绝 app_not_running，绝不把 Python 认作 Antigravity
        wrong_pid_proc = subprocess.run(
            [str(DIST_GUI_BIN), "tree", "--direct", "--app", "Antigravity", "--pid", str(os.getpid())],
            capture_output=True,
            text=True,
            timeout=15,
        )
        wrong_info = json.loads(wrong_pid_proc.stdout)
        self.assertFalse(wrong_info["ok"], wrong_info)
        self.assertEqual(wrong_info["detail"], "app_not_running", wrong_info)

        # 2) 在临时目录编译一个最小隔离 macOS AppKit 宿主 SynapseIsoColdHost.app：
        #    故意在启动 0.35s 后调用 makeKeyAndOrderFront(nil) 模拟 Electron 延迟建窗行为，验证 launchApp(hides=true) 全程零夺焦！
        bundle_name = f"SynapseIsoColdHost{os.getpid()}"
        app_bundle = self.root / f"{bundle_name}.app"
        macos_dir = app_bundle / "Contents" / "MacOS"
        macos_dir.mkdir(parents=True)
        bundle_id = f"local.synapse.isocold.{os.getpid()}"
        (app_bundle / "Contents" / "Info.plist").write_text(
            f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>{bundle_name}</string>
  <key>CFBundleIdentifier</key><string>{bundle_id}</string>
  <key>CFBundleName</key><string>{bundle_name}</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
</dict>
</plist>
""",
            encoding="utf-8",
        )
        host_swift = self.root / "iso_host.swift"
        host_swift.write_text(
            """import AppKit
import Foundation

final class AppDelegate: NSObject, NSApplicationDelegate {
    var window: NSWindow!
    func applicationDidFinishLaunching(_ notification: Notification) {
        let win = NSWindow(
            contentRect: NSRect(x: 140, y: 140, width: 880, height: 620),
            styleMask: [.titled, .closable, .resizable],
            backing: .buffered,
            defer: false
        )
        win.title = "AgentSynapse"
        let scroll = NSScrollView(frame: NSRect(x: 260, y: 24, width: 580, height: 90))
        let tv = NSTextView(frame: NSRect(x: 0, y: 0, width: 580, height: 90))
        tv.isEditable = true
        tv.isSelectable = true
        tv.string = ""
        scroll.documentView = tv
        win.contentView?.addSubview(scroll)
        self.window = win
        // 模拟 Electron 延迟 250ms 建窗并调用 makeKeyAndOrderFront，验证隐藏态启动彻底阻断其抢前台
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
            win.makeKeyAndOrderFront(nil)
            win.makeFirstResponder(tv)
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
""",
            encoding="utf-8",
        )
        exe_path = macos_dir / bundle_name
        comp = subprocess.run(
            ["swiftc", str(host_swift), "-o", str(exe_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(comp.returncode, 0, comp.stderr)

        # 启动前确认该隔离宿主进程确实不存在
        pre_pgrep = subprocess.run(["pgrep", "-x", bundle_name], capture_output=True, text=True)
        self.assertNotEqual(pre_pgrep.returncode, 0, f"隔离宿主启动前不应存在: {pre_pgrep.stdout}")

        launched_pid: Optional[int] = None
        try:
            l_proc = subprocess.run(
                [
                    str(DIST_GUI_BIN),
                    "launch-app",
                    "--direct",
                    "--app",
                    bundle_name,
                    "--app-path",
                    str(app_bundle),
                    "--no-activate",
                    "--wait-window",
                    "10",
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            l_info = json.loads(l_proc.stdout)
            launched_pid = l_info.get("pid") if isinstance(l_info.get("pid"), int) else None
            self.assertTrue(l_info.get("ok"), l_info)
            self.assertTrue(l_info.get("launched"), l_info)
            self.assertFalse(l_info.get("alreadyRunning"), l_info)
            self.assertEqual(l_info.get("observedBundleId"), bundle_id)
            self.assertIs(l_info.get("focusStolen"), False, l_info)
            self.assertIs(l_info.get("activationObserved"), False, l_info)
        finally:
            if launched_pid and launched_pid > 0:
                try:
                    os.kill(launched_pid, 15)
                except OSError:
                    pass
            subprocess.run(["pkill", "-x", bundle_name], capture_output=True)

    # ==================================================================
    # Item 3: 全量 8 宿主禁用与安全 MCP 接入 / 移除 / 防复活 / 归属与损坏保护
    # ==================================================================
    def _seed_all_8_hosts_in_fake_home(self) -> dict[str, Path]:
        """在隔离 fake_home 中按 integrate._host_specs 真实路径为全部 8 家宿主铺设带既有其他 MCP、注释和设置的配置文件。"""
        h = self.fake_home
        paths: dict[str, Path] = {
            "agy": h / ".gemini" / "config" / "mcp_config.json",
            "codex": h / ".codex" / "config.toml",
            "claude": h / ".claude.json",
            "zcode": h / ".zcode" / "cli" / "config.json",
            "opencode": h / ".config" / "opencode" / "opencode.json",
            "gemini": h / ".gemini" / "settings.json",
            "cursor": h / ".cursor" / "mcp.json",
            "windsurf": h / ".codeium" / "windsurf" / "mcp_config.json",
        }
        for hid, p in paths.items():
            p.parent.mkdir(parents=True, exist_ok=True)
            if hid == "codex":
                p.write_text(
                    '# 用户顶层注释必须保留\nmodel = "gpt-5.4"\n\n[mcp_servers.other-tool]\ncommand = "npx"\nargs = ["other-mcp"]\n',
                    encoding="utf-8",
                )
            elif hid == "zcode":
                p.write_text(
                    '{\n  // ZCode 顶部行注释必须保留\n  "theme": "dark",\n  /* 块注释：已有其他 MCP */\n  "mcp": {\n    "servers": {\n      "keep-me": {\n        "command": "npx",\n        "args": ["keep-me"]\n      }\n    }\n  }\n}\n',
                    encoding="utf-8",
                )
            elif hid == "opencode":
                p.write_text(
                    '{\n  "$schema": "https://opencode.ai/config.json",\n  "mcp": {\n    "existing-oc": {\n      "type": "local",\n      "command": ["oc-helper"],\n      "enabled": true\n    }\n  }\n}\n',
                    encoding="utf-8",
                )
            else:
                p.write_text(
                    json.dumps(
                        {
                            "userSetting": f"preserve-{hid}",
                            "mcpServers": {
                                f"existing-{hid}": {"command": "node", "args": [f"{hid}-helper.js"]},
                            },
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
        (h / ".claude").mkdir(exist_ok=True)
        # 在隔离 fake_home 安装全部 8 家宿主的本地 .app 或可执行 CLI（纯文件系统安装标记，绝不靠配置残留推断）
        for app_name in ("Antigravity.app", "ChatGPT.app", "Claude.app", "ZCode.app", "Cursor.app", "Windsurf.app"):
            (h / "Applications" / app_name).mkdir(parents=True, exist_ok=True)
        bin_dir = h / ".local" / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        for cli_name in ("opencode", "gemini"):
            cpath = bin_dir / cli_name
            cpath.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            cpath.chmod(0o755)
        return paths

    def _legacy_skill_path(self, hid: str) -> Path:
        """测试夹具辅助：仅用于预埋既有旧 Skill 副本以验证仅 MCP 桥接绝不触碰或误删任何既有 Skill。"""
        h = self.fake_home
        rel_map = {
            "agy": ".gemini/config/skills/agent-synapse/SKILL.md",
            "codex": ".codex/skills/agent-synapse/SKILL.md",
            "claude": ".claude/skills/agent-synapse/SKILL.md",
            "zcode": ".zcode/skills/agent-synapse/SKILL.md",
            "opencode": ".config/opencode/skills/agent-synapse/SKILL.md",
            "gemini": ".gemini/skills/agent-synapse/SKILL.md",
            "cursor": ".cursor/skills/agent-synapse/SKILL.md",
            "windsurf": ".codeium/windsurf/skills/agent-synapse/SKILL.md",
        }
        return h / rel_map[hid]

    def test_item3_all_8_hosts_disable_mcp_removal_apply_skip_reenable_and_comments_preserved(self) -> None:
        paths = self._seed_all_8_hosts_in_fake_home()
        all_hosts = ("agy", "codex", "claude", "zcode", "opencode", "gemini", "cursor", "windsurf")

        # 预埋既有旧 Skill 副本以验证全量 apply 与 remove 均零触碰
        legacy_skill_before: dict[str, bytes] = {}
        for hid in all_hosts:
            sk_p = self._legacy_skill_path(hid)
            sk_p.parent.mkdir(parents=True, exist_ok=True)
            sk_p.write_text(f"# Pre-existing skill for {hid}\n", encoding="utf-8")
            legacy_skill_before[hid] = sk_p.read_bytes()

        # 1) 全量 integrate apply：8 宿主全部仅写入 MCP，记录归属账本，保留既有 MCP、注释与旧 Skill
        ap = cli.main(["integrate", "apply"])
        self.assertTrue(ap["ok"], ap)
        by_id = {r["id"]: r for r in ap["results"]}
        self.assertEqual(set(by_id.keys()), set(all_hosts))
        for hid in all_hosts:
            self.assertEqual(by_id[hid]["mcp"], "updated", by_id[hid])
            self.assertTrue(by_id[hid]["reloadRequired"], by_id[hid])
            self.assertEqual(self._legacy_skill_path(hid).read_bytes(), legacy_skill_before[hid])
            raw = paths[hid].read_text(encoding="utf-8")
            self.assertIn("agent-synapse", raw)
            if hid == "zcode":
                self.assertIn("// ZCode 顶部行注释必须保留", raw)
                self.assertIn("/* 块注释：已有其他 MCP */", raw)
                self.assertIn('"keep-me"', raw)
                self.assertIn('"theme": "dark"', raw)
            elif hid == "codex":
                self.assertIn("# 用户顶层注释必须保留", raw)
                self.assertIn("[mcp_servers.other-tool]", raw)
            elif hid == "opencode":
                self.assertIn('"existing-oc"', raw)
            else:
                self.assertIn(f'"existing-{hid}"', raw)
                self.assertIn(f'"preserve-{hid}"', raw)

        # 2) 逐宿主验证：
        #    (a) 仅禁用路由（不勾选移除 MCP）-> MCP 保持存在，路由拦截生效；
        #    (b) 禁用并移除由 Synapse 安装且未改动的 MCP -> MCP 被干净移除，旧 Skill 完好保留，注释与邻居 MCP 完好保留，明确标记 hostReloadRequired=True；
        #    (c) 全量 integrate apply 绝不静默复活任何禁用宿主（mcpAction=skipped_disabled）；
        #    (d) 单宿主 apply 未带 --reenable 明确拒绝（agent_disabled_requires_reenable）；
        #    (e) 重新启用：仅启用路由不自动装回 MCP；显式 --apply-mcp 才恢复接入 MCP。
        for hid in all_hosts:
            skill_spec = self._legacy_skill_path(hid)
            had_skill = skill_spec.is_file()

            # (a) 仅禁用路由
            d_only = cli.main(["config", "disable", "--agent", hid])
            self.assertIn(hid, d_only["config"]["disabledAgents"])
            st_a = integrate.status(host=hid, home=self.fake_home)["hosts"][0]
            self.assertTrue(st_a["disabled"])
            self.assertTrue(st_a["mcpConfigured"])
            pol_a = cfg_mod.evaluate_route_policy(hid, cfg=cfg_mod.load_config(home=self.fake_home))
            self.assertFalse(pol_a["allowed"])
            self.assertEqual(pol_a["blockedReason"], "route_policy_blocked:agent_disabled")

            # (b) 禁用并安全移除 MCP（CLI 与 MCP 双入口交替覆盖）
            if hid in ("zcode", "claude", "cursor", "windsurf"):
                m_dis = mcp_server.handle_rpc_message({
                    "jsonrpc": "2.0",
                    "id": 31,
                    "method": "tools/call",
                    "params": {
                        "name": "synapse_config",
                        "arguments": {"action": "disable", "agent": hid, "removeMcp": True},
                    },
                })
                self.assertFalse(m_dis["result"]["isError"], m_dis)
                rem_res = json.loads(m_dis["result"]["content"][0]["text"])["integration"]["results"][0]
            else:
                rem_res = cli.main(["config", "disable", "--agent", hid, "--remove-mcp"])["integration"]["results"][0]

            self.assertEqual(rem_res["mcp"], "removed", (hid, rem_res))
            self.assertTrue(rem_res["configRemoved"], (hid, rem_res))
            self.assertTrue(rem_res["reloadRequired"], (hid, rem_res))
            if had_skill and skill_spec is not None:
                self.assertTrue(skill_spec.is_file(), f"{hid} 禁用并仅移除 MCP 时误删了 SKILL.md!")
            after_rem_raw = paths[hid].read_text(encoding="utf-8")
            self.assertNotIn("agent-synapse", after_rem_raw, f"{hid} 未干净移除 agent-synapse")
            if hid == "zcode":
                self.assertIn("// ZCode 顶部行注释必须保留", after_rem_raw)
                self.assertIn("/* 块注释：已有其他 MCP */", after_rem_raw)
                self.assertIn('"keep-me"', after_rem_raw)
            elif hid == "codex":
                self.assertIn("# 用户顶层注释必须保留", after_rem_raw)
                self.assertIn("[mcp_servers.other-tool]", after_rem_raw)

            # 重复移除幂等安全（absent）
            rem_again = cli.main(["integrate", "remove", "--host", hid, "--mcp-only"])["results"][0]
            self.assertEqual(rem_again["mcp"], "absent")
            if had_skill and skill_spec is not None:
                self.assertTrue(skill_spec.is_file(), f"{hid} integrate remove --mcp-only 误删了 SKILL.md!")

            # (c) 全量 integrate apply 绝不复活已禁用的 hid
            ap_all = cli.main(["integrate", "apply"])
            r_in_all = next(r for r in ap_all["results"] if r["id"] == hid)
            self.assertEqual(r_in_all["mcp"], "skipped_disabled", (hid, r_in_all))
            self.assertNotIn("agent-synapse", paths[hid].read_text(encoding="utf-8"))

            # (d) 单宿主 apply 未显式 --reenable 必须拒绝，不静默改回启用
            ap_single_blocked = integrate.apply(host=hid, home=self.fake_home)
            self.assertFalse(ap_single_blocked["ok"])
            self.assertEqual(ap_single_blocked["results"][0]["skipped"], "agent_disabled_requires_reenable")
            self.assertEqual(ap_single_blocked["results"][0]["mcp"], "skipped_disabled")
            self.assertIn(hid, cfg_mod.load_config(home=self.fake_home)["disabledAgents"])

            # (e) 重新启用：先只恢复路由（不装回 MCP），再显式 --apply-mcp 恢复接入
            en_only = cli.main(["config", "enable", "--agent", hid])
            self.assertNotIn(hid, en_only["config"]["disabledAgents"])
            self.assertNotIn("agent-synapse", paths[hid].read_text(encoding="utf-8"))

            en_with_mcp = cli.main(["config", "enable", "--agent", hid, "--apply-mcp"])
            self.assertEqual(en_with_mcp["integration"]["results"][0]["mcp"], "updated")
            self.assertIn("agent-synapse", paths[hid].read_text(encoding="utf-8"))

    def test_item3_provenance_custom_shared_corrupted_concurrent_write_failure_and_backup_restore(self) -> None:
        """保护反例全集：历史无归属、用户改写、同名自定义、共享配置、损坏文件、并发修改、写失败回滚及备份恢复重试。"""
        paths = self._seed_all_8_hosts_in_fake_home()

        # 1) 同名自定义项（从未在归属账本登记）：apply 不覆盖（refused_custom_entry），remove 不删除（refused_unverified_provenance）
        custom_cursor = {
            "mcpServers": {
                "agent-synapse": {"command": "/opt/user-custom/my-synapse-proxy", "args": ["--custom"]},
                "other": {"command": "node", "args": ["a.js"]},
            }
        }
        paths["cursor"].write_text(json.dumps(custom_cursor, indent=2) + "\n", encoding="utf-8")
        before_cursor = paths["cursor"].read_text(encoding="utf-8")
        ap_cur = integrate.apply(host="cursor", mcp_only=True, home=self.fake_home)
        self.assertEqual(ap_cur["results"][0]["mcp"], "refused_custom_entry")
        self.assertEqual(paths["cursor"].read_text(encoding="utf-8"), before_cursor)

        rm_cur = integrate.remove(host="cursor", mcp_only=True, home=self.fake_home)
        self.assertFalse(rm_cur["results"][0]["configRemoved"])
        self.assertEqual(rm_cur["results"][0]["mcp"], "refused_unverified_provenance")
        self.assertEqual(paths["cursor"].read_text(encoding="utf-8"), before_cursor)

        # 2) 历史无归属账本条目（命令形似 synapse mcp，但 integrations.json 无记录）：拒绝盲删用户历史手写配置
        hist_agy = {
            "mcpServers": {
                "agent-synapse": {"command": "synapse", "args": ["mcp"]},
                "keep": {"command": "npx", "args": ["keep"]},
            }
        }
        paths["agy"].write_text(json.dumps(hist_agy, indent=2) + "\n", encoding="utf-8")
        before_agy = paths["agy"].read_text(encoding="utf-8")
        rm_hist = integrate.remove(host="agy", mcp_only=True, home=self.fake_home)
        self.assertFalse(rm_hist["results"][0]["configRemoved"])
        self.assertEqual(rm_hist["results"][0]["mcp"], "refused_unverified_provenance")
        self.assertEqual(paths["agy"].read_text(encoding="utf-8"), before_agy)

        # 3) 由 Synapse 安装后用户手工修改了条目（如加了自定义 env / args）：拒绝覆盖或删除用户改动
        ap_zc = integrate.apply(host="zcode", mcp_only=True, home=self.fake_home)
        self.assertTrue(ap_zc["ok"])
        edited_zc = re.sub(
            r'(\[\s*"mcp"\s*\])',
            '["mcp", "--user-flag"]',
            paths["zcode"].read_text(encoding="utf-8"),
            count=1,
        )
        paths["zcode"].write_text(edited_zc, encoding="utf-8")
        rm_edited = integrate.remove(host="zcode", mcp_only=True, home=self.fake_home)
        self.assertFalse(rm_edited["results"][0]["configRemoved"])
        self.assertEqual(rm_edited["results"][0]["mcp"], "refused_modified_by_user")
        self.assertEqual(paths["zcode"].read_text(encoding="utf-8"), edited_zc)

        # 4) 共享配置文件保护：当 OPENCODE_CONFIG 指向与 zcode 同一配置文件且 opencode 仍启用时，禁用 zcode 移除 MCP 必须拒绝删除共享项
        shared_cfg = self.root / "shared-opencode-zcode.jsonc"
        shutil.copy2(paths["opencode"], shared_cfg)
        with mock.patch.dict(os.environ, {"OPENCODE_CONFIG": str(shared_cfg)}):
            orig_specs = integrate._host_specs

            def shared_specs(home: Optional[Path] = None) -> list[dict[str, Any]]:
                items = orig_specs(home)
                for it in items:
                    if it["id"] in ("zcode", "opencode"):
                        it["mcpFile"] = shared_cfg
                return items

            with mock.patch.object(integrate, "_host_specs", side_effect=shared_specs):
                integrate.apply(host="zcode", mcp_only=True, home=self.fake_home)
                integrate.apply(host="opencode", mcp_only=True, home=self.fake_home)
                cfg_mod.set_agent_disabled("zcode", True, home=self.fake_home)
                rm_shared = integrate.remove(host="zcode", mcp_only=True, home=self.fake_home)
                self.assertFalse(rm_shared["results"][0]["configRemoved"])
                self.assertEqual(rm_shared["results"][0]["mcp"], "refused_shared_config_in_use")
                self.assertIn("agent-synapse", shared_cfg.read_text(encoding="utf-8"))
                cfg_mod.set_agent_disabled("zcode", False, home=self.fake_home)

        # 5) 损坏的 JSONC 与损坏的 TOML：必须报错停止，原文件字节级零改动
        broken_json = '{\n  // broken\n  "mcpServers": {\n'
        paths["gemini"].write_text(broken_json, encoding="utf-8")
        ap_broken_j = integrate.apply(host="gemini", mcp_only=True, home=self.fake_home)
        self.assertFalse(ap_broken_j["ok"])
        self.assertEqual(ap_broken_j["results"][0]["mcp"], "refused_corrupted_config")
        self.assertEqual(paths["gemini"].read_text(encoding="utf-8"), broken_json)

        broken_toml = '[mcp_servers.bad\ncommand = "unclosed\n'
        paths["codex"].write_text(broken_toml, encoding="utf-8")
        ap_broken_t = integrate.apply(host="codex", mcp_only=True, home=self.fake_home)
        self.assertFalse(ap_broken_t["ok"])
        self.assertEqual(ap_broken_t["results"][0]["mcp"], "refused_corrupted_config")
        self.assertEqual(paths["codex"].read_text(encoding="utf-8"), broken_toml)

        # 6) 并发变化拦截：读取后、原子替换前外部进程并发改写了宿主文件 -> refused_concurrent_modification，保留外部新内容
        valid_windsurf = json.dumps({"mcpServers": {"keep": {"command": "k"}}}, indent=2) + "\n"
        paths["windsurf"].write_text(valid_windsurf, encoding="utf-8")
        orig_atomic = integrate._safe_atomic_write_with_backup

        def simulate_concurrent_edit(path: Path, new_text: str, *, expected_before_bytes: Optional[bytes], validator: Any) -> tuple[bool, str, Optional[str]]:
            concurrent_text = json.dumps({"mcpServers": {"keep": {"command": "k"}, "concurrent_user": {"command": "u"}}}, indent=2) + "\n"
            path.write_text(concurrent_text, encoding="utf-8")
            return orig_atomic(path, new_text, expected_before_bytes=expected_before_bytes, validator=validator)

        with mock.patch.object(integrate, "_safe_atomic_write_with_backup", side_effect=simulate_concurrent_edit):
            ap_conc = integrate.apply(host="windsurf", mcp_only=True, home=self.fake_home)
        self.assertFalse(ap_conc["ok"])
        self.assertEqual(ap_conc["results"][0]["mcp"], "refused_concurrent_modification")
        self.assertIn("concurrent_user", paths["windsurf"].read_text(encoding="utf-8"))

        # 7) 写入失败自动回滚 + .synapse-bak 显式恢复与重试成功
        clean_ws = json.dumps({"mcpServers": {"keep": {"command": "k"}}}, indent=2) + "\n"
        paths["windsurf"].write_text(clean_ws, encoding="utf-8")
        with mock.patch("synapse.integrate.os.replace", side_effect=OSError("disk_full_simulated")):
            ap_fail = integrate.apply(host="windsurf", mcp_only=True, home=self.fake_home)
        self.assertFalse(ap_fail["ok"])
        self.assertTrue(ap_fail["results"][0]["mcp"].startswith("write_failed:"), ap_fail)
        self.assertEqual(paths["windsurf"].read_text(encoding="utf-8"), clean_ws)

        # 正常 apply 生成 .synapse-bak -> 模拟外部损坏 -> integrate restore 恢复备份 -> 重试成功
        ap_ws_ok = cli.main(["integrate", "apply", "--host", "windsurf", "--mcp-only"])
        self.assertTrue(ap_ws_ok["ok"])
        self.assertTrue(Path(str(paths["windsurf"]) + ".synapse-bak").is_file())
        paths["windsurf"].write_text("{corrupted_after_apply", encoding="utf-8")
        restored = cli.main(["integrate", "restore", "--host", "windsurf"])
        self.assertEqual(restored["action"], "restore")
        self.assertEqual(paths["windsurf"].read_text(encoding="utf-8"), clean_ws)
        retry_ok = cli.main(["integrate", "apply", "--host", "windsurf", "--mcp-only"])
        self.assertTrue(retry_ok["ok"], retry_ok)
        self.assertIn("agent-synapse", paths["windsurf"].read_text(encoding="utf-8"))

    def test_item3_all_8_hosts_legacy_pre_ledger_preview_confirm_cancel_and_negative_guards(self) -> None:
        """覆盖全量 8 宿主真实历史无账本旧格式：不自动收编/不自动删、预览零环境变量值泄露、默认取消、精确令牌绑定、确认仅删 MCP、负例拒绝。"""
        paths = self._seed_all_8_hosts_in_fake_home()
        all_hosts = ("agy", "codex", "claude", "zcode", "opencode", "gemini", "cursor", "windsurf")

        # 在 fake_home/.local/bin/synapse 放置受信任的可执行 synapse 入口
        trusted_bin = self.fake_home / ".local" / "bin" / "synapse"
        trusted_bin.parent.mkdir(parents=True, exist_ok=True)
        trusted_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        trusted_bin.chmod(0o755)

        secret_legacy_path = "/legacy/secret-token-path-DO-NOT-LEAK-7749:/opt/old/bin:/usr/bin"
        self.assertNotEqual(secret_legacy_path, os.environ.get("PATH", ""))

        # 先按旧版 integrate apply 真实写入格式在全部 8 个宿主构造历史配置与 Skill，随后彻底删除 integrations.json 模拟旧安装无账本现场
        for hid in all_hosts:
            sk_file = self._legacy_skill_path(hid)
            sk_file.parent.mkdir(parents=True, exist_ok=True)
            sk_file.write_text("# Legacy Skill Must Stay\n", encoding="utf-8")

            if hid == "codex":
                legacy_toml = (
                    f'{integrate.TOML_BEGIN}\n'
                    f'[mcp_servers.agent-synapse]\n'
                    f'command = "{trusted_bin}"\n'
                    f'args = ["mcp"]\n\n'
                    f'[mcp_servers.agent-synapse.env]\n'
                    f'PATH = "{secret_legacy_path}"\n'
                    f'{integrate.TOML_END}\n'
                )
                paths[hid].write_text(paths[hid].read_text(encoding="utf-8").rstrip() + "\n\n" + legacy_toml, encoding="utf-8")
            elif hid == "opencode":
                oc_entry = {
                    "type": "local",
                    "command": [str(trusted_bin), "mcp"],
                    "enabled": True,
                    "environment": {"PATH": secret_legacy_path},
                }
                paths[hid].write_text(
                    integrate._jsonc_upsert_path(paths[hid].read_text(encoding="utf-8"), ["mcp"], "agent-synapse", oc_entry),
                    encoding="utf-8",
                )
            elif hid == "zcode":
                zc_entry = {"command": str(trusted_bin), "args": ["mcp"], "env": {"PATH": secret_legacy_path}}
                paths[hid].write_text(
                    integrate._jsonc_upsert_path(paths[hid].read_text(encoding="utf-8"), ["mcp", "servers"], "agent-synapse", zc_entry),
                    encoding="utf-8",
                )
            else:
                std_entry = {"command": str(trusted_bin), "args": ["mcp"], "env": {"PATH": secret_legacy_path}}
                paths[hid].write_text(
                    integrate._jsonc_upsert_path(paths[hid].read_text(encoding="utf-8"), ["mcpServers"], "agent-synapse", std_entry),
                    encoding="utf-8",
                )

        ledger_file = self.syn_home / "integrations.json"
        ledger_file.unlink(missing_ok=True)
        self.assertFalse(ledger_file.exists())

        # 确认没有任何 force_unowned 参数或 --force-unowned 批量强删后门
        with self.assertRaises(TypeError):
            integrate.remove(host="zcode", mcp_only=True, force_unowned=True)  # type: ignore[call-arg]
        with self.assertRaises(SystemExit):
            cli.main(["integrate", "remove", "--host", "zcode", "--force-unowned"])

        # 逐宿主验证：status 不收编 -> 未确认 remove 拒绝并返回零泄密预览 -> 错误令牌/文件并发微改拒绝 -> 确认令牌仅移除 MCP 并保留注释/邻居/Skill -> restore 后仍可二次干净移除
        tokens_by_host: dict[str, str] = {}
        for hid in all_hosts:
            before_raw = paths[hid].read_text(encoding="utf-8")
            st = integrate.status(host=hid, home=self.fake_home)["hosts"][0]
            self.assertEqual(st["mcpOwnership"], "unverified_provenance", (hid, st))
            self.assertFalse(ledger_file.exists(), f"{hid}: status 不得自动收编创建账本")

            # 未带确认令牌直接 remove：必须拒绝（默认不删），但给出 legacyConfirmable=True 与不含任何环境变量值的预览
            unconfirmed = integrate.remove(host=hid, mcp_only=True, home=self.fake_home)
            r0 = unconfirmed["results"][0]
            self.assertEqual(r0["mcp"], "refused_unverified_provenance", (hid, r0))
            self.assertFalse(r0["configRemoved"])
            self.assertTrue(r0["legacyConfirmable"], (hid, r0))
            self.assertEqual(paths[hid].read_text(encoding="utf-8"), before_raw)
            self.assertFalse(ledger_file.exists(), f"{hid}: 未确认移除不得自动写入账本")

            # CLI preview-legacy 同样零改动且不泄露 secret_legacy_path
            cli_prev = cli.main(["integrate", "preview-legacy", "--host", hid])
            self.assertTrue(cli_prev["legacyConfirmable"], (hid, cli_prev))
            dumped_preview = json.dumps([unconfirmed, cli_prev], ensure_ascii=False)
            self.assertNotIn("DO-NOT-LEAK-7749", dumped_preview, f"{hid}: 预览泄露了环境变量值!")
            self.assertNotIn(secret_legacy_path, dumped_preview, f"{hid}: 预览泄露了 PATH 值!")

            prev_obj = cli_prev["legacyPreview"]
            self.assertEqual(prev_obj["host"], hid)
            self.assertEqual(prev_obj["commandSummary"], f"{trusted_bin} mcp")
            self.assertEqual(prev_obj["envKeys"], ["PATH"])
            self.assertTrue(prev_obj["reloadRequired"])
            tok = prev_obj["confirmToken"]
            tokens_by_host[hid] = tok

        # 精确绑定校验 1：跨宿主冒用令牌（拿 agy 的 token 删 zcode）-> refused_confirmation_mismatch
        zc_before = paths["zcode"].read_text(encoding="utf-8")
        wrong_host_rm = integrate.remove(
            host="zcode", mcp_only=True, home=self.fake_home, confirm_legacy_token=tokens_by_host["agy"]
        )
        self.assertFalse(wrong_host_rm["ok"])
        self.assertEqual(wrong_host_rm["results"][0]["mcp"], "refused_confirmation_mismatch")
        self.assertEqual(paths["zcode"].read_text(encoding="utf-8"), zc_before)

        # 精确绑定校验 2：不允许批量 host="all" 或非 mcp_only 使用历史确认令牌
        with self.assertRaisesRegex(ValueError, "legacy_confirm_requires_single_host_mcp_only"):
            integrate.remove(host="all", mcp_only=True, home=self.fake_home, confirm_legacy_token=tokens_by_host["zcode"])
        with self.assertRaisesRegex(ValueError, "legacy_confirm_requires_single_host_mcp_only"):
            integrate.remove(host="zcode", mcp_only=False, home=self.fake_home, confirm_legacy_token=tokens_by_host["zcode"])

        # 精确绑定校验 3：预览后文件发生哪怕 1 个字节的注释/空白变化，旧令牌立即失效（refused_confirmation_mismatch）
        paths["zcode"].write_text(zc_before + "\n", encoding="utf-8")
        stale_rm = integrate.remove(
            host="zcode", mcp_only=True, home=self.fake_home, confirm_legacy_token=tokens_by_host["zcode"]
        )
        self.assertFalse(stale_rm["ok"])
        self.assertEqual(stale_rm["results"][0]["mcp"], "refused_confirmation_mismatch")
        paths["zcode"].write_text(zc_before, encoding="utf-8")

        # 精确绑定校验 4：共享配置冲突时，即使持有合法确认令牌也必须拒绝（refused_shared_config_in_use）
        orig_specs = integrate._host_specs

        def shared_zc_oc(home: Optional[Path] = None) -> list[dict[str, Any]]:
            specs = orig_specs(home)
            for s in specs:
                if s["id"] == "opencode":
                    s["mcpFile"] = paths["zcode"]
            return specs

        with mock.patch.object(integrate, "_host_specs", side_effect=shared_zc_oc):
            shared_rm = integrate.remove(
                host="zcode", mcp_only=True, home=self.fake_home, confirm_legacy_token=tokens_by_host["zcode"]
            )
            self.assertEqual(shared_rm["results"][0]["mcp"], "refused_shared_config_in_use")
        self.assertEqual(paths["zcode"].read_text(encoding="utf-8"), zc_before)

        # 正式二次确认移除全部 8 宿主（覆盖 integrate remove / config disable CLI / synapse_config MCP 三种公开入口）
        for idx, hid in enumerate(all_hosts):
            sk_file = self._legacy_skill_path(hid)
            tok = tokens_by_host[hid]

            if idx % 3 == 0:
                res_item = cli.main(["integrate", "remove", "--host", hid, "--mcp-only", "--confirm-legacy", tok])["results"][0]
            elif idx % 3 == 1:
                res_item = cli.main(["config", "disable", "--agent", hid, "--remove-mcp", "--confirm-legacy", tok])["integration"]["results"][0]
            else:
                rpc = mcp_server.handle_rpc_message({
                    "jsonrpc": "2.0",
                    "id": 80 + idx,
                    "method": "tools/call",
                    "params": {
                        "name": "synapse_config",
                        "arguments": {
                            "action": "disable",
                            "agent": hid,
                            "removeMcp": True,
                            "confirmLegacyToken": tok,
                        },
                    },
                })
                self.assertFalse(rpc["result"]["isError"], (hid, rpc))
                res_item = json.loads(rpc["result"]["content"][0]["text"])["integration"]["results"][0]

            self.assertEqual(res_item["mcp"], "removed", (hid, res_item))
            self.assertTrue(res_item["configRemoved"])
            self.assertTrue(res_item["reloadRequired"])
            after_txt = paths[hid].read_text(encoding="utf-8")
            self.assertNotIn("agent-synapse", after_txt, f"{hid}: 未移除历史 agent-synapse")
            if sk_file is not None:
                self.assertTrue(sk_file.is_file(), f"{hid}: 二次确认仅移除 MCP 时误删了 SKILL.md")
            if hid == "zcode":
                self.assertIn("// ZCode 顶部行注释必须保留", after_txt)
                self.assertIn("/* 块注释：已有其他 MCP */", after_txt)
                self.assertIn('"keep-me"', after_txt)
            elif hid == "codex":
                self.assertIn("# 用户顶层注释必须保留", after_txt)
                self.assertIn("[mcp_servers.other-tool]", after_txt)
            elif hid == "opencode":
                self.assertIn('"existing-oc"', after_txt)
            else:
                self.assertIn(f'"existing-{hid}"', after_txt)

            # 移除后再用 backup restore：条目恢复且归属保持 managed_unmodified，可再次无令牌安全移除
            cfg_mod.set_agent_disabled(hid, False, home=self.fake_home)
            rest = integrate.restore_backup(hid, home=self.fake_home)
            self.assertTrue(rest["ok"], (hid, rest))
            st_rest = integrate.status(host=hid, home=self.fake_home)["hosts"][0]
            self.assertEqual(st_rest["mcpOwnership"], "managed_unmodified", (hid, st_rest))
            second_rm = integrate.remove(host=hid, mcp_only=True, home=self.fake_home)["results"][0]
            self.assertEqual(second_rm["mcp"], "removed", (hid, second_rm))

        # 非单一可信旧格式的负例全集：裸命令、未知路径、额外参数、额外字段、额外环境变量、TOML 越界段，一律 legacyConfirmable=False 拒绝
        ledger_file.unlink(missing_ok=True)
        negative_json_entries = [
            {"command": "synapse", "args": ["mcp"], "env": {"PATH": "/usr/bin"}},
            {"command": "/opt/untrusted/synapse", "args": ["mcp"], "env": {"PATH": "/usr/bin"}},
            {"command": str(trusted_bin), "args": ["mcp", "--flag"], "env": {"PATH": "/usr/bin"}},
            {"command": str(trusted_bin), "args": ["mcp"], "env": {"PATH": "/usr/bin"}, "extraField": True},
            {"command": str(trusted_bin), "args": ["mcp"], "env": {"PATH": "/usr/bin", "SECRET": "1"}},
            {"command": str(trusted_bin), "args": ["mcp"]},
        ]
        for bad_entry in negative_json_entries:
            payload_txt = json.dumps({"mcp": {"servers": {"keep": {"command": "echo"}, "agent-synapse": bad_entry}}}, indent=2) + "\n"
            paths["zcode"].write_text(payload_txt, encoding="utf-8")
            prev_bad = integrate.preview_legacy_mcp_removal("zcode", home=self.fake_home)
            self.assertFalse(prev_bad["legacyConfirmable"], (bad_entry, prev_bad))
            rm_bad = integrate.remove(host="zcode", mcp_only=True, home=self.fake_home)["results"][0]
            self.assertEqual(rm_bad["mcp"], "refused_unverified_provenance")
            self.assertFalse(rm_bad["legacyConfirmable"])
            self.assertEqual(paths["zcode"].read_text(encoding="utf-8"), payload_txt)

        bad_toml = (
            f'{integrate.TOML_BEGIN}\n'
            f'[mcp_servers.agent-synapse]\n'
            f'command = "{trusted_bin}"\n'
            f'args = ["mcp"]\n'
            f'custom_key = "nope"\n\n'
            f'[mcp_servers.agent-synapse.env]\n'
            f'PATH = "/usr/bin"\n'
            f'{integrate.TOML_END}\n'
        )
        paths["codex"].write_text(bad_toml, encoding="utf-8")
        self.assertFalse(integrate.preview_legacy_mcp_removal("codex", home=self.fake_home)["legacyConfirmable"])

    def test_item3_guard_replay_counterexamples_strict_bool_atomic_ledger_and_scoped_restore(self) -> None:
        """逐项覆盖 guard_replay 数据丢失与类型反例：非布尔参数写前拒绝、破损账本拒覆写、账本写失败回滚、单快照防并发丢写、restore 保新设置与保归属。"""
        paths = self._seed_all_8_hosts_in_fake_home()
        integrate.apply(host="zcode", mcp_only=True, home=self.fake_home)
        zc_before = paths["zcode"].read_bytes()
        cfg_before = (self.syn_home / "config.json").read_bytes()

        # 1) 非布尔参数（尤其是字符串 "false"、"true"、整数 0/1）必须在写 config.json 或宿主配置之前直接报错拒绝
        for bad_val in ("false", "true", "", 0, 1, [], {}):
            r_dis = mcp_server.handle_rpc_message({
                "jsonrpc": "2.0",
                "id": 91,
                "method": "tools/call",
                "params": {
                    "name": "synapse_config",
                    "arguments": {"action": "disable", "agent": "zcode", "removeMcp": bad_val},
                },
            })
            self.assertTrue(r_dis["result"]["isError"], (bad_val, r_dis))
            self.assertEqual((self.syn_home / "config.json").read_bytes(), cfg_before)
            self.assertEqual(paths["zcode"].read_bytes(), zc_before)
            self.assertNotIn("zcode", cfg_mod.load_config(home=self.fake_home)["disabledAgents"])

            r_en = mcp_server.handle_rpc_message({
                "jsonrpc": "2.0",
                "id": 92,
                "method": "tools/call",
                "params": {
                    "name": "synapse_config",
                    "arguments": {"action": "enable", "agent": "zcode", "applyMcp": bad_val},
                },
            })
            self.assertTrue(r_en["result"]["isError"], (bad_val, r_en))
            self.assertEqual((self.syn_home / "config.json").read_bytes(), cfg_before)
            self.assertEqual(paths["zcode"].read_bytes(), zc_before)

            with self.assertRaises(ValueError):
                integrate.apply(host="zcode", mcp_only=bad_val, home=self.fake_home)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                integrate.remove(host="zcode", mcp_only=bad_val, home=self.fake_home)  # type: ignore[arg-type]

        # 2) restore_backup 不得覆盖备份之后用户新增的设置（如 new_setting = "later"），且恢复后保持 managed_unmodified 并可再次移除
        integrate.apply(host="agy", mcp_only=True, home=self.fake_home)
        integrate.remove(host="agy", mcp_only=True, home=self.fake_home)
        agy_after_rm = json.loads(paths["agy"].read_text(encoding="utf-8"))
        agy_after_rm["new_setting"] = "later"
        paths["agy"].write_text(json.dumps(agy_after_rm, indent=2) + "\n", encoding="utf-8")
        rest_merged = integrate.restore_backup("agy", home=self.fake_home)
        self.assertTrue(rest_merged["ok"])
        self.assertEqual(rest_merged["restoreMode"], "scoped_merge_preserving_newer_settings")
        agy_restored_doc = json.loads(paths["agy"].read_text(encoding="utf-8"))
        self.assertEqual(agy_restored_doc.get("new_setting"), "later")
        self.assertEqual(
            integrate.status(host="agy", home=self.fake_home)["hosts"][0]["mcpOwnership"],
            "managed_unmodified",
        )
        # 正常 apply -> remove -> restore_backup（无额外改动）同样保持归属并可再次干净移除
        integrate.apply(host="cursor", mcp_only=True, home=self.fake_home)
        integrate.remove(host="cursor", mcp_only=True, home=self.fake_home)
        integrate.restore_backup("cursor", home=self.fake_home)
        self.assertEqual(
            integrate.status(host="cursor", home=self.fake_home)["hosts"][0]["mcpOwnership"],
            "managed_unmodified",
        )
        self.assertEqual(
            integrate.remove(host="cursor", mcp_only=True, home=self.fake_home)["results"][0]["mcp"],
            "removed",
        )
        # 若用户在备份之后自行写入了冲突的自定义 agent-synapse 条目，restore_backup 必须明确拒绝冲突，不覆盖用户新条目
        cur_doc = json.loads(paths["cursor"].read_text(encoding="utf-8"))
        cur_doc["mcpServers"]["agent-synapse"] = {"command": "/custom/conflict", "args": ["x"]}
        paths["cursor"].write_text(json.dumps(cur_doc, indent=2) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "restore_conflict_post_backup_changes"):
            integrate.restore_backup("cursor", home=self.fake_home)
        self.assertEqual(
            json.loads(paths["cursor"].read_text(encoding="utf-8"))["mcpServers"]["agent-synapse"]["command"],
            "/custom/conflict",
        )

        # 3) 账本落盘失败（failed_ledger）：必须回滚宿主配置文件与 Skill，绝不留下无归属孤儿或报 ok=True
        gemini_clean = paths["gemini"].read_text(encoding="utf-8")
        orig_replace = integrate.os.replace

        def fail_only_ledger_replace(src: Any, dst: Any) -> None:
            if str(dst).endswith("integrations.json"):
                raise OSError("simulated_ledger_disk_full")
            orig_replace(src, dst)

        with mock.patch("synapse.integrate.os.replace", side_effect=fail_only_ledger_replace):
            ap_lfail = integrate.apply(host="gemini", mcp_only=False, home=self.fake_home)
        self.assertFalse(ap_lfail["ok"])
        self.assertEqual(paths["gemini"].read_text(encoding="utf-8"), gemini_clean)
        self.assertEqual(
            integrate.status(host="gemini", home=self.fake_home)["hosts"][0]["mcpOwnership"],
            "absent",
        )

        # 4) 同一读取快照 + 临替换复核（edit_after_check）：_inspect_mcp_state 返回后、写盘前并发修改文件，必须保留用户新内容
        integrate.apply(host="claude", mcp_only=True, home=self.fake_home)
        orig_inspect = integrate._inspect_mcp_state

        def concurrent_edit_after_inspect(spec_arg: dict[str, Any], ledger_arg: dict[str, Any]) -> tuple[str, Optional[str]]:
            res = orig_inspect(spec_arg, ledger_arg)
            cur = json.loads(paths["claude"].read_text(encoding="utf-8"))
            cur["keep_me"] = 1
            paths["claude"].write_text(json.dumps(cur), encoding="utf-8")
            return res

        with mock.patch.object(integrate, "_inspect_mcp_state", side_effect=concurrent_edit_after_inspect):
            rm_race = integrate.remove(host="claude", mcp_only=True, home=self.fake_home)
        self.assertFalse(rm_race["ok"])
        self.assertEqual(rm_race["results"][0]["mcp"], "refused_concurrent_modification")
        self.assertEqual(json.loads(paths["claude"].read_text(encoding="utf-8")).get("keep_me"), 1)

        # 5) 破损账本保护（ledger_corrupt）：integrations.json 损坏时绝不用空表覆写，且不产生无归属写入
        ledger_path = self.syn_home / "integrations.json"
        corrupted_ledger_raw = "{broken_ledger_do_not_clobber"
        ledger_path.write_text(corrupted_ledger_raw, encoding="utf-8")
        gemini_before_corrupt = paths["gemini"].read_text(encoding="utf-8")
        ap_corrupt = integrate.apply(host="gemini", mcp_only=True, home=self.fake_home)
        self.assertFalse(ap_corrupt["ok"])
        self.assertEqual(ap_corrupt.get("ledgerError"), "corrupted_integration_ledger")
        self.assertEqual(ap_corrupt["results"][0]["mcp"], "refused_corrupted_ledger")
        self.assertEqual(ledger_path.read_text(encoding="utf-8"), corrupted_ledger_raw)
        self.assertEqual(paths["gemini"].read_text(encoding="utf-8"), gemini_before_corrupt)

        rm_corrupt = integrate.remove(host="claude", mcp_only=True, home=self.fake_home)
        self.assertFalse(rm_corrupt["ok"])
        self.assertEqual(rm_corrupt["results"][0]["mcp"], "refused_corrupted_ledger")
        self.assertEqual(ledger_path.read_text(encoding="utf-8"), corrupted_ledger_raw)
        with self.assertRaisesRegex(ValueError, "corrupted_integration_ledger"):
            integrate.restore_backup("agy", home=self.fake_home)

    # ==================================================================
    # R12: 打包版 Antigravity 拉起前夺焦风险拦截、热态唯一实收、同名假宿主、超时丢回执与旧长驻 MCP 防重发兼容
    # ==================================================================
    def _build_synthetic_app_bundle(self, name: str, bundle_id: str, marker_file: Path, *, with_asar: bool) -> Path:
        app_dir = self.root / name
        macos_dir = app_dir / "Contents" / "MacOS"
        res_dir = app_dir / "Contents" / "Resources"
        macos_dir.mkdir(parents=True, exist_ok=True)
        res_dir.mkdir(parents=True, exist_ok=True)
        (app_dir / "Contents" / "Info.plist").write_text(
            f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>Antigravity</string>
  <key>CFBundleIdentifier</key><string>{bundle_id}</string>
  <key>CFBundleName</key><string>Antigravity</string>
  <key>CFBundlePackageType</key><string>APPL</string>
</dict>
</plist>
""",
            encoding="utf-8",
        )
        exe = macos_dir / "Antigravity"
        exe.write_text(f"#!/bin/sh\necho spawned >> '{marker_file}'\nexit 0\n", encoding="utf-8")
        exe.chmod(0o755)
        if with_asar:
            (res_dir / "app.asar").write_text("packaged-asar", encoding="utf-8")
        return app_dir

    def test_r12_prelaunch_risk_backoff_warm_delivery_impostor_and_non_strict_flags(self) -> None:
        """真实 dist/synapse-gui + Python 全入口核验：
        (1) 严格禁切窗（含旧客户端 --no-activate 与新客户端 --no-flash）对未运行打包版 Antigravity 在拉起前退避（0 启动、0 夺焦、0 写、0 切通道、禁重发）；
        (2) 同名假宿主（CFBundleIdentifier 不符）在拉起前拒绝 bundle_mismatch（0 启动、禁重发）；
        (3) 严格禁切窗下热态已运行 Antigravity 唯一实收（0 launch-app 调用）；
        (4) 非严格模式（noFlash=False）向 launch-app 透传 --allow-self-activate 保留既有冷启能力。
        """
        self.assertTrue(DIST_GUI_BIN.is_file(), f"缺少 {DIST_GUI_BIN}")
        spawn_marker = self.root / "unexpected_spawn.marker"
        packaged_agy = self._build_synthetic_app_bundle(
            "PackagedAntigravity.app", "com.google.antigravity", spawn_marker, with_asar=True
        )
        impostor_agy = self._build_synthetic_app_bundle(
            "ImpostorAntigravity.app", "com.fake.impostor", spawn_marker, with_asar=False
        )

        # 1a) 旧客户端兼容：旧长驻 MCP 仅传 --no-activate（不带 --no-flash 也不带 --allow-self-activate）直调原生引擎
        old_cli_proc = subprocess.run(
            [
                str(DIST_GUI_BIN),
                "launch-app",
                "--direct",
                "--app",
                "Antigravity",
                "--app-path",
                str(packaged_agy),
                "--wait-window",
                "5",
                "--wait-composer",
                "--no-activate",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(old_cli_proc.returncode, 0)
        old_cli_info = json.loads(old_cli_proc.stdout)
        self.assertFalse(old_cli_info["ok"])
        self.assertEqual(old_cli_info["detail"], "preflight_cold_start_focus_risk_no_flash")
        self.assertFalse(old_cli_info["launched"])
        self.assertFalse(old_cli_info["focusStolen"])
        self.assertFalse(old_cli_info["activationObserved"])
        self.assertIn("Antigravity", str(old_cli_info.get("guidance") or ""))
        self.assertFalse(spawn_marker.exists(), "严格模式下绝不允许实际拉起打包版 Antigravity 进程")

        # 1b) Python MCP / bus.send_message 严格 noFlash=True 调真实 dist/synapse-gui launch-app：拉起前退避、autoResendAllowed=False、零切 CLI/ACP
        real_launch_calls: list[list[str]] = []

        def hybrid_gui_runner(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
            if cmd[1] == "bg-send":
                if "--pid" in cmd:
                    raise AssertionError(f"拉起前退避后绝不允许执行第二次 bg-send: {cmd}")
                return subprocess.CompletedProcess(
                    cmd, 1, stdout=json.dumps({"ok": False, "action": "bg-send", "detail": "app_not_running"}), stderr=""
                )
            if cmd[1] == "launch-app":
                direct_cmd = [str(DIST_GUI_BIN), "launch-app", "--direct", *cmd[2:]]
                real_launch_calls.append(direct_cmd)
                return subprocess.run(direct_cmd, capture_output=True, text=True, timeout=timeout)
            raise AssertionError(f"unexpected cmd: {cmd}")

        with (
            mock.patch.object(adapters, "find_gui_bin", return_value=str(DIST_GUI_BIN)),
            mock.patch.object(adapters, "_run", side_effect=hybrid_gui_runner),
            mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"),
        ):
            res_risk = mcp_server.dispatch_tool(
                "synapse_send",
                {
                    "from": self.caller_spec,
                    "to": self.target_spec,
                    "mode": "app",
                    "app": "Antigravity",
                    "noFlash": True,
                    "launchIfClosed": True,
                    "launchAppPath": str(packaged_agy),
                    "text": "严格禁切窗预拉起风险拦截",
                },
            )
        self.assertEqual(len(real_launch_calls), 1)
        self.assertIn("--no-flash", real_launch_calls[0])
        self.assertEqual(res_risk["status"], "deferred_no_flash")
        self.assertEqual(res_risk["resolvedMode"], "app")
        self.assertEqual(res_risk["deliveryState"], "deferred")
        self.assertEqual(res_risk["detail"], "preflight_cold_start_focus_risk_no_flash")
        self.assertEqual(res_risk["receiptDetail"], "preflight_cold_start_focus_risk_no_flash")
        self.assertFalse(res_risk["focusStolen"])
        self.assertFalse(res_risk["coldStart"]["launched"])
        self.assertFalse(res_risk["submitObserved"])
        self.assertFalse(res_risk["receiptVerified"])
        self.assertFalse(res_risk["autoResendAllowed"])
        self.assertIn("Antigravity", res_risk.get("guidance", ""))
        self.assertFalse(spawn_marker.exists())

        # 2) 同名假宿主（ImpostorAntigravity.app, CFBundleIdentifier=com.fake.impostor）：即使在非严格模式下也在拉起前拒绝 bundle_mismatch
        real_launch_calls.clear()
        with (
            mock.patch.object(adapters, "find_gui_bin", return_value=str(DIST_GUI_BIN)),
            mock.patch.object(adapters, "_run", side_effect=hybrid_gui_runner),
            mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"),
        ):
            res_fake = bus.send_message(
                self.target_spec,
                "同名假宿主拦截测试",
                caller_spec=self.caller_spec,
                mode="app",
                no_flash=False,
                launch_if_closed=True,
                launch_app_path=str(impostor_agy),
            )
        self.assertEqual(len(real_launch_calls), 1)
        self.assertIn("--allow-self-activate", real_launch_calls[0])
        self.assertEqual(res_fake["detail"], "cold_start_failed:bundle_mismatch")
        self.assertEqual(res_fake["receiptDetail"], "cold_start_failed:bundle_mismatch")
        self.assertFalse(res_fake["coldStart"]["launched"])
        self.assertFalse(res_fake["autoResendAllowed"])
        self.assertFalse(res_fake["receiptVerified"])
        self.assertFalse(spawn_marker.exists())

        # 3) 严格禁切窗（noFlash=True）下热态已运行 Antigravity：0 次 launch-app，单次 bg-send 唯一权威实收
        warm_calls: list[str] = []

        def warm_gui_runner(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
            warm_calls.append(cmd[1])
            if cmd[1] != "bg-send":
                raise AssertionError(f"热态已运行时绝不应触发 {cmd[1]}")
            txt = cmd[cmd.index("--text") + 1]
            _append_agy_row(
                self.tpath,
                {
                    "step_index": 77,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "status": "DONE",
                    "content": f"<USER_REQUEST>\n{txt}\n</USER_REQUEST>",
                },
            )
            return subprocess.CompletedProcess(
                cmd, 1, stdout=json.dumps({"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}), stderr=""
            )

        with (
            mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"),
            mock.patch.object(adapters, "_run", side_effect=warm_gui_runner),
            mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"),
        ):
            res_warm = bus.send_message(
                self.target_spec,
                "热态严格禁切窗唯一实收",
                caller_spec=self.caller_spec,
                mode="app",
                no_flash=True,
                launch_if_closed=True,
            )
        self.assertEqual(warm_calls, ["bg-send"])
        self.assertEqual(res_warm["status"], "woken")
        self.assertEqual(res_warm["deliveryState"], "delivered_verified")
        self.assertTrue(res_warm["receiptVerified"])
        self.assertEqual(res_warm["receiptAnchor"], 77)

    def test_r12_real_truecold_evidence_old_mcp_compatibility_and_timeout_lost_receipt_guards(self) -> None:
        """真实 truecold-send.json 回执重放、旧长驻 MCP 误写 autoResendAllowed=true 防重发兼容与超时/丢回执保护。"""
        # 1) 真实现场回执重放（来自 truecold-send.json 的原生 coldStart 数据）
        real_field_cold_start = {
            "action": "launch-app",
            "activationObserved": True,
            "alreadyRunning": False,
            "app": "Antigravity",
            "composerReady": False,
            "detail": "launch_focus_stolen_no_flash",
            "elapsedMs": 2737,
            "expectedBundleId": "com.google.antigravity",
            "focusStolen": True,
            "frontmostAfter": "Antigravity",
            "frontmostBefore": "ChatGPT",
            "launched": True,
            "observedBundleId": "com.google.antigravity",
            "ok": False,
            "pid": 97018,
            "windowCount": 1,
        }
        replay_calls: list[str] = []

        def replay_field_gui(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
            replay_calls.append(cmd[1])
            if cmd[1] == "bg-send" and len(replay_calls) == 1:
                return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": "app_not_running"}), stderr="")
            if cmd[1] == "launch-app":
                return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps(real_field_cold_start), stderr="")
            raise AssertionError(f"must not call {cmd}")

        with (
            mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"),
            mock.patch.object(adapters, "_run", side_effect=replay_field_gui),
            mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"),
        ):
            replayed = mcp_server.dispatch_tool(
                "synapse_send",
                {
                    "from": self.caller_spec,
                    "to": self.target_spec,
                    "mode": "app",
                    "app": "Antigravity",
                    "noFlash": True,
                    "launchIfClosed": True,
                    "newConversation": True,
                    "text": "SYNAPSE-COLD-REPLAY",
                },
            )
        self.assertEqual(replay_calls, ["bg-send", "launch-app"])
        self.assertEqual(replayed["status"], "deferred_no_flash")
        self.assertEqual(replayed["detail"], "cold_start_focus_stolen_no_flash")
        self.assertFalse(replayed["autoResendAllowed"])
        self.assertFalse(replayed["submitObserved"])
        self.assertFalse(replayed["receiptVerified"])

        # 2) 兼容旧长驻 MCP 落盘记录：模拟旧内存 MCP 将 detail="cold_start_failed:launch_focus_stolen_no_flash"
        #    或 "cold_start_failed:preflight_cold_start_focus_risk_no_flash" 且 autoResendAllowed=True 写入 task.json 与对话记录；
        #    验证 status / list / conversations / wake-retry / recover_tasks 全部强制 autoResendAllowed=False、0 重发、0 误认外部同文！
        for idx, legacy_detail in enumerate(
            (
                "cold_start_failed:launch_focus_stolen_no_flash",
                "cold_start_failed:preflight_cold_start_focus_risk_no_flash",
            ),
            start=1,
        ):
            prep = bus.prepare(self.caller_spec, self.target_spec, f"旧长驻MCP兼容单-{idx}", wake_mode="app", return_via="wake", no_flash=True)
            tid = prep["task"]
            # 先模拟目标完成但回传由旧进程写入了错误的 autoResendAllowed=True
            tdir = bus.task_folder(tid)
            tfile = tdir / "task.json"
            trec = json.loads(tfile.read_text(encoding="utf-8"))
            wake_body = f"【Synapse 完成】agy:{tid[:8]} 已完成"
            trec.update({
                "status": "deferred_no_flash",
                "event": "stop",
                "binding": {"anchor": 1, "transcript": str(self.tpath)},
                "replySequence": 2,
                "executionCompletedAt": int(time.time()),
                "deliveryState": "deferred",
                "deliveryPhase": "deferred_pre_send",
                "wakeChannel": "app",
                "detail": legacy_detail,
                "receiptDetail": legacy_detail,
                "focusStolen": "focus_stolen" in legacy_detail,
                "coldStart": dict(real_field_cold_start, detail=legacy_detail.split(":", 1)[1]),
                "autoResendAllowed": True,
                "submitObserved": False,
                "receiptVerified": False,
                "lastWakeMessage": wake_body,
            })
            tfile.write_text(json.dumps(trec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            # 往 Codex rollout 注入一条外部同文用户消息，确认绝不会被误认领
            rollout = self.codex_home / "sessions" / f"rollout-{self.caller_session}.jsonl"
            with rollout.open("a", encoding="utf-8") as rf:
                rf.write(json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": wake_body}}) + "\n")

            st_view = bus.status_of(tid)
            self.assertFalse(st_view["autoResendAllowed"], (legacy_detail, st_view))
            diag = bus.diagnose_task_recovery(bus.load_task(tid), tdir)
            self.assertEqual(diag["state"], "deferred_manual", (legacy_detail, diag))
            self.assertFalse(diag["canAutoRecover"])

            with mock.patch.object(adapters, "wake_caller", side_effect=AssertionError("旧客户端冷启阻断单绝不允许触发重复投递")):
                rec_summary = bus.recover_tasks(source="test_r12")
                self.assertEqual(rec_summary.get("retriedPreSend", 0), 0)
                wr = bus.wake_retry(tid)
            self.assertFalse(wr["autoResendAllowed"])
            self.assertFalse(wr["receiptVerified"])
            self.assertEqual(wr["deliveryState"], "deferred")

        # 3) 超时与丢回执反例（launch_timeout / rpc_response_lost / rpc_write_partial / bg_send_timeout）：
        #    全部必须 autoResendAllowed=False、submitObserved=False、receiptVerified=False、零二次写入
        for fault in ("launch_timeout", "rpc_response_lost", "rpc_write_partial", "bg_send_timeout"):
            f_calls: list[str] = []

            def fault_gui(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
                f_calls.append(cmd[1])
                if cmd[1] == "bg-send":
                    if fault == "bg_send_timeout":
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": "app_not_running"}), stderr="")
                if cmd[1] == "launch-app":
                    if fault == "launch_timeout":
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"ok": False, "detail": fault}), stderr="")
                raise AssertionError(f"unexpected {cmd}")

            with (
                mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"),
                mock.patch.object(adapters, "_run", side_effect=fault_gui),
                mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"),
            ):
                f_res = bus.send_message(
                    self.target_spec,
                    f"故障反例-{fault}",
                    caller_spec=self.caller_spec,
                    mode="app",
                    no_flash=True,
                    launch_if_closed=True,
                )
            expected_seq = ["bg-send"] if fault == "bg_send_timeout" else ["bg-send", "launch-app"]
            self.assertEqual(f_calls, expected_seq, fault)
            self.assertEqual(f_res["deliveryState"], "submitted_unconfirmed", fault)
            self.assertFalse(f_res["autoResendAllowed"], fault)
            self.assertFalse(f_res["submitObserved"], fault)
            self.assertFalse(f_res["receiptVerified"], fault)

    def test_item3_mcp_startup_recover_cooldown_deduplicates_concurrent_boots(self) -> None:
        """验证 MCP 启动恢复 5 秒冷却期内多进程并发拉起只跑一次 recover_tasks（工具描述契约归并至唯一 stdio 校验）。"""
        calls = [0]

        def fake_recover(source: str = "startup") -> dict[str, Any]:
            calls[0] += 1
            return {"ok": True}

        stamp = self.syn_home / ".last_mcp_startup_recover"
        stamp.unlink(missing_ok=True)
        with mock.patch.object(bus, "recover_tasks", side_effect=fake_recover):
            for _ in range(3):
                inp = io.BytesIO(b"")
                out = io.BytesIO()
                mcp_server.serve_stdio(inp, out)
                # 等待后台 daemon 线程完成判断
                time.sleep(0.05)
        self.assertEqual(calls[0], 1)


if __name__ == "__main__":
    unittest.main()
