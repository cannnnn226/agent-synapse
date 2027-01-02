"""任务监控台工作摘要提取、脱敏、显式标题与 CLI/MCP 入口回归测试。"""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synapse import acp_client, adapters, bus, cli, mcp_server, summary


def _mcp_call(name: str, arguments: dict) -> dict:
    resp = mcp_server.handle_rpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )
    assert resp is not None
    res = resp["result"]
    return {"isError": bool(res.get("isError")), "data": json.loads(res["content"][0]["text"])}


class TestTaskWorkSummary(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="synapse_summary_")
        self.root = Path(self._td.name)
        self.home = self.root / "synapse_home"
        self.brain = self.root / "brain"
        self.sess = "sess-sum-001"
        tpath = self.brain / self.sess / ".system_generated/logs/transcript_full.jsonl"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        tpath.write_text("", encoding="utf-8")
        self._env = mock.patch.dict(
            os.environ,
            {
                "SYNAPSE_HOME": str(self.home),
                "AGY_BRAIN_DIR": str(self.brain),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            },
            clear=False,
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._td.cleanup()

    def test_explicit_title_priority_and_secret_redaction(self) -> None:
        # 显式标题优先，且同样经过敏感凭据与路径脱敏
        d, f = summary.extract_work_summary(
            "一段很长的原始指令",
            explicit_title="修复反重力提前回传（token=sk-1234567890abcdef123456）",
        )
        self.assertEqual(d, "修复反重力提前回传")
        self.assertNotIn("sk-1234567890", f or "")

        # 纯凭据/敏感信息返回 (None, None)，绝不编造
        d2, f2 = summary.extract_work_summary(
            "api_key=sk-1234567890abcdef123456 ghp_abcdefghijklmnopqrstuvwxyz123456 AUTH_TOKEN=abc12345"
        )
        self.assertIsNone(d2)
        self.assertIsNone(f2)

        # 混合凭据、邮箱、手机号、临时截图名与绝对路径全部脱敏
        d3, f3 = summary.extract_work_summary(
            "修复登录鉴权失败，参考 /Users/demo/secret/a.png 和 media_1798628176038_e35a4da8.png，Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig，邮箱 dev@example.com，手机 13800138000"
        )
        self.assertIsNotNone(d3)
        for forbidden in ("/Users/", "media_1798", "Bearer", "eyJhbGci", "dev@example.com", "13800138000"):
            self.assertNotIn(forbidden, d3 or "")
            self.assertNotIn(forbidden, f3 or "")
        self.assertIn("修复登录鉴权失败", d3 or "")

    def test_multi_task_same_session_distinct_and_long_mixed_truncation(self) -> None:
        # 同会话 6 条近似真实任务提取结果互不相同、无路径/无标记/不重复会话名
        raws = [
            "[synapse:ee100003000000000000000000000000]\n\n用户指定由本会话接手 Agent Synapse。我是主控会话的 Codex，之前在 /Users/demo/projects/agent-synapse 的 main@d53fea5 暂存了 synapse/acp_client.py。请核对现状和归属，独立评审这些变更。",
            "[synapse:ee100001000000000000000000000000]\n\n执行 tmp/synapse-3b1d541/r5/task.md 全部三项，含安装重启。",
            "[synapse:ee100002000000000000000000000000]\n\n原任务ee100001继续。最后执行 tmp/synapse-3b1d541/r5/last.md，补齐今天全部功能及缺陷在全量 CLI 和 Agent 的实现与回归，最终安装重启。",
            "[synapse:ee100004000000000000000000000000]\n\nP0先修提前返回，再完成所有返工和安装重启。立即执行 tmp/synapse-3b1d541/r6/task.md，只在最后回复。",
            "[synapse:ee100005000000000000000000000000]\n\nR6退回。P0新版仍提前报错且漏结束。立即执行 tmp/synapse-3b1d541/r6b/task.md，先修P0。",
            "[synapse:ee100006000000000000000000000000]\n\n给任务监控台每条记录加工作摘要。先完成原P0，再执行 tmp/synapse-3b1d541/r6b/subtitle/task.md，含安装重启。",
        ]
        extracted = []
        for r in raws:
            d, f = summary.extract_work_summary(r, session_title="AgentSynapse")
            self.assertIsNotNone(d)
            self.assertNotIn("[synapse:", d or "")
            self.assertNotIn("tmp/", d or "")
            self.assertNotIn("/Users/", d or "")
            self.assertNotIn("AgentSynapse", d or "")
            extracted.append(d)
        self.assertEqual(len(set(extracted)), len(raws), f"同会话多任务摘要发生碰撞: {extracted}")

        # 超长中英混排正文单行截断且悬停全量摘要保留更多安全信息
        long_text = "重构 AgentSynapse Native Swift TaskMonitor 卡片自适应行高与中文英文混排单行省略号截断逻辑，并补充窄窗防重叠自动化回归验证"
        d_long, f_long = summary.extract_work_summary(long_text)
        self.assertIsNotNone(d_long)
        self.assertTrue((d_long or "").endswith("…"))
        self.assertLessEqual(len(d_long or ""), 39)
        self.assertGreater(len(f_long or ""), len(d_long or ""))

    def test_cli_and_mcp_prepare_run_send_persist_safe_summary_without_full_dialogue(self) -> None:
        # 1. CLI prepare（含显式 --title 与自动提取，且 task.json 不落完整原始对话或密钥）
        with mock.patch("sys.stdin", io.StringIO("修复反重力提前回传，附密钥 sk-99887766554433221100aabbcc")):
            p_auto = cli.main(["prepare", "--from", "codex:019c0000-0000-7000-8000-000000000001", "--to", f"agy:{self.sess}", "--wake-mode", "notify"])
        t_auto = json.loads((self.home / "dispatches" / p_auto["task"] / "task.json").read_text(encoding="utf-8"))
        self.assertIn("修复反重力提前回传", t_auto.get("summary", ""))
        self.assertNotIn("sk-99887766554433221100aabbcc", json.dumps(t_auto, ensure_ascii=False))
        self.assertNotIn("prompt", t_auto)  # prepare 不落完整原始对话

        r_prep_mcp = _mcp_call("synapse_prepare", {
            "from": "codex:019c0000-0000-7000-8000-000000000001",
            "to": f"agy:{self.sess}",
            "wakeMode": "notify",
            "prompt": "详细排查并补齐测试",
            "title": "补齐 CLI 和 Agent 回归测试",
        })
        self.assertFalse(r_prep_mcp["isError"])
        t_mcp = json.loads((self.home / "dispatches" / r_prep_mcp["data"]["task"] / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(t_mcp["title"], "补齐 CLI 和 Agent 回归测试")
        self.assertEqual(t_mcp["summary"], "补齐 CLI 和 Agent 回归测试")

        # 2. CLI & MCP send（单向消息记录脱敏摘要，绝不把凭据写进 task.json）
        with mock.patch.object(adapters, "send_macos_notification", return_value=True):
            r_send = cli.main([
                "send",
                "--from", "codex:019c0000-0000-7000-8000-000000000001",
                "--to", "cursor:sess-cur-1",
                "--mode", "notify",
                "--title", "同步回归验收结果",
                "--text", "token=ghp_1234567890abcdefghij1234567890abcdef 完成",
            ])
        send_dirs = [d for d in (self.home / "dispatches").iterdir() if d.name.startswith("send-")]
        self.assertEqual(len(send_dirs), 1)
        s_rec = json.loads((send_dirs[0] / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(s_rec["title"], "同步回归验收结果")
        self.assertEqual(s_rec["summary"], "同步回归验收结果")
        self.assertNotIn("ghp_1234567890", json.dumps(s_rec, ensure_ascii=False))

        # 3. MCP run（带显式 title）
        fake_proto = SimpleNamespace(ok=True, text="OK", transport="acp", session_id="s1", stop_reason="end_turn", returncode=0, error=None)
        with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=fake_proto):
            r_run = _mcp_call("synapse_run", {"to": "opencode", "prompt": "check", "title": "协议直连巡检"})
        self.assertFalse(r_run["isError"])
        t_run = json.loads((self.home / "dispatches" / r_run["data"]["task"] / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(t_run["title"], "协议直连巡检")
        self.assertEqual(t_run["summary"], "协议直连巡检")

    def test_r7_redaction_edge_cases_and_53_char_explicit_title_end_to_end(self) -> None:
        # 1. 邮箱紧接中文、北美带国家码括号电话、任意相对源码路径全部脱敏；普通中文与版本号/日期不被误删
        d1, f1 = summary.extract_work_summary(
            "请通知 foo@bar.com请查收，紧急联系 +1 (415) 555-0199 或 (415) 555-0199，修复 src/module/file.swift 与 pkg/auth/login.py，保持 v2.5.1 与 2026-12-30 正常"
        )
        self.assertIsNotNone(d1)
        for leaked in ("foo@bar.com", "415", "555-0199", "src/module/file.swift", "pkg/auth/login.py"):
            self.assertNotIn(leaked, d1 or "")
            self.assertNotIn(leaked, f1 or "")
        self.assertIn("v2.5.1", f1 or "")
        self.assertIn("2026-12-30", f1 or "")

        # 2. 完整 53 字显式标题端到端：CLI prepare / MCP prepare / send / run 均保留完整安全 title 与 summaryFull，尾部关键字可检索
        long_title_53 = "修复反重力与跨宿主共享输入框并发误投并补齐全部历史旧记录脱敏恢复和双环境隔离回归验收与尾部检索关键字验证完"
        self.assertEqual(len(long_title_53), 53)

        with mock.patch("sys.stdin", io.StringIO("执行全量回归并核验")):
            p_cli = cli.main([
                "prepare", "--from", "codex:019c0000-0000-7000-8000-000000000001",
                "--to", f"agy:{self.sess}", "--wake-mode", "notify", "--title", long_title_53,
            ])
        rec_prep = json.loads((self.home / "dispatches" / p_cli["task"] / "task.json").read_text(encoding="utf-8"))
        self.assertTrue(rec_prep["summary"].endswith("…"))
        self.assertEqual(rec_prep["title"], long_title_53)
        self.assertEqual(rec_prep["summaryFull"], long_title_53)
        self.assertIn("尾部检索关键字验证", rec_prep["summaryFull"])
        self.assertNotIn("prompt", rec_prep)

        with mock.patch.object(adapters, "send_macos_notification", return_value=True):
            cli.main([
                "send", "--from", "codex:019c0000-0000-7000-8000-000000000001",
                "--to", "cursor:sess-cur-53", "--mode", "notify",
                "--title", long_title_53, "--text", "正文已发送",
            ])
        send_dirs = [d for d in (self.home / "dispatches").iterdir() if d.name.startswith("send-")]
        rec_send = json.loads((send_dirs[-1] / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(rec_send["title"], long_title_53)
        self.assertEqual(rec_send["summaryFull"], long_title_53)
        self.assertTrue(rec_send["summary"].endswith("…"))

    def test_r7_shared_editor_non_atomic_deferral_and_atomic_channel_controls(self) -> None:
        # 1. CLI / MCP / wake-back 遇到 preflight_shared_editor_non_atomic_submit 时安全退避、零微闪、零重发
        import subprocess
        gui_cmds: list[list[str]] = []

        def fake_gui_defer(cmd: list[str], timeout: int = 30):
            gui_cmds.append(list(cmd))
            return subprocess.CompletedProcess(
                cmd, 1,
                stdout=json.dumps({"ok": False, "action": "bg-send", "detail": "preflight_shared_editor_non_atomic_submit"}),
                stderr="",
            )

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_gui_defer), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            r_cli = cli.main(["send", "--to", f"agy:{self.sess}", "--mode", "app", "--window", "Alpha", "--text", "test"])
            r_mcp = _mcp_call("synapse_send", {"to": f"agy:{self.sess}", "mode": "app", "window": "Alpha", "noFlash": True, "text": "test"})

        self.assertEqual(r_cli["deliveryState"], "deferred")
        self.assertEqual(r_cli["receiptDetail"], "preflight_shared_editor_non_atomic_submit")
        self.assertFalse(r_cli["autoResendAllowed"])
        self.assertFalse(r_mcp["isError"])
        self.assertEqual(r_mcp["data"]["status"], "deferred_no_flash")
        self.assertEqual(r_mcp["data"]["receiptDetail"], "preflight_shared_editor_non_atomic_submit")
        self.assertFalse(r_mcp["data"]["autoResendAllowed"])
        # 绝不升级到 --allow-flash / focus / paste
        self.assertEqual(len(gui_cmds), 2)
        for c in gui_cmds:
            self.assertNotIn("--allow-flash", c)
            self.assertEqual(c[1], "bg-send")

        # 2. 正常成功对照：原子原生通道（OpenCode bound_session 真实本地回环 HTTP Server）端到端投递并唯一实收
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        stored_msgs: list[dict] = []

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args): pass
            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path.startswith("/api/"):
                    path = path[4:]
                if path == "/session/ses_r7live000001":
                    body = {"id": "ses_r7live000001", "projectID": "proj_r7", "location": {"directory": "/tmp/r7"}}
                elif path == "/session/ses_r7live000001/inbox":
                    body = []
                elif path == "/session/ses_r7live000001/message":
                    body = list(stored_msgs)
                elif path.startswith("/session/ses_r7live000001/message/"):
                    mid = path.rsplit("/", 1)[-1]
                    body = next((m for m in stored_msgs if m["id"] == mid), {})
                else:
                    self.send_response(404); self.end_headers(); return
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
                self.wfile.write(raw)
            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                req = json.loads(self.rfile.read(n).decode("utf-8"))
                ev = {"id": req["id"], "type": "user", "sessionID": "ses_r7live000001", "text": req["text"], "payload": {"text": req["text"]}}
                stored_msgs.append(ev)
                raw = json.dumps(ev).encode("utf-8")
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
                self.wfile.write(raw)

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            cli.main([
                "bind-session", "--target", "opencode:ses_r7live000001",
                "--server-url", f"http://127.0.0.1:{port}",
                "--project", "proj_r7", "--directory", "/tmp/r7", "--host", "wave", "--tty", "/dev/ttys099",
            ])
            r_live = cli.main([
                "send", "--to", "opencode:ses_r7live000001", "--mode", "tui", "--app", "Wave",
                "--tty", "/dev/ttys099", "--title", "真实回环原子通道投递验证", "--text", "R7_LOOPBACK_ATOMIC_OK",
            ])
            self.assertTrue(r_live["receiptVerified"])
            self.assertEqual(r_live["deliveryState"], "delivered_verified")
            self.assertEqual(len(stored_msgs), 1)
            self.assertEqual(stored_msgs[0]["text"], "R7_LOOPBACK_ATOMIC_OK")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_r7_session_title_resolution_index_rename_and_no_prompt_leak(self):
        import sqlite3
        from synapse import adapters

        home = self.home
        agy_root = home / ".gemini/antigravity"
        brain = agy_root / "brain"
        brain.mkdir(parents=True, exist_ok=True)
        cx_home = home / ".codex"
        cx_home.mkdir(parents=True, exist_ok=True)
        oc_db = home / "opencode.db"

        ag_id = "11111111-1111-4111-8111-111111111111"
        cx_id = "33333333-3333-7333-8333-333333333333"
        cx_unnamed = "44444444-4444-7444-8444-444444444444"
        oc_id = "sess_opencode_py_1"

        with sqlite3.connect(agy_root / "conversation_summaries.db") as con:
            con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT)")
            con.execute("INSERT INTO conversation_summaries VALUES (?, ?)", (ag_id, "Calendar Agent"))
            con.commit()

        with sqlite3.connect(cx_home / "state_5.sqlite") as con:
            con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, archived INTEGER, cwd TEXT, rollout_path TEXT)")
            con.execute("INSERT INTO threads VALUES (?, ?, 0, '/tmp', '')", (cx_id, "RAW-PROMPT-LONG"))
            con.execute("INSERT INTO threads VALUES (?, ?, 0, '/tmp', '')", (cx_unnamed, "RAW-UNNAMED-PROMPT"))
            con.commit()

        idx_file = cx_home / "session_index.jsonl"
        idx_file.write_text(
            "\n".join([
                json.dumps({"id": cx_id, "thread_name": "Old Example", "updated_at": "2026-12-30T01:01:01.000Z"}),
                "{not-json",
                json.dumps({"id": cx_id, "thread_name": "   ", "updated_at": "2026-12-30T01:01:02.000Z"}),
                json.dumps({"id": cx_id, "thread_name": "Archive review", "updated_at": "2026-12-30T01:01:03.000Z"}),
            ]) + "\n",
            encoding="utf-8",
        )

        with sqlite3.connect(oc_db) as con:
            con.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, title TEXT, time_archived INTEGER)")
            con.execute("INSERT INTO session_v2 VALUES (?, ?, NULL)", (oc_id, "OpenCode Native Title"))
            con.commit()

        old_env = {k: os.environ.get(k) for k in ("AGY_BRAIN_DIR", "CODEX_HOME", "OPENCODE_DB_PATH")}
        os.environ["AGY_BRAIN_DIR"] = str(brain)
        os.environ["CODEX_HOME"] = str(cx_home)
        os.environ["OPENCODE_DB_PATH"] = str(oc_db)
        try:
            self.assertEqual(adapters._resolve_caller_session_title("agy", ag_id), "Calendar Agent")
            self.assertEqual(adapters._resolve_caller_session_title("codex", cx_id), "Archive review")
            # 未进入 session_index.jsonl 的 Codex 会话不得退回 threads.title 原始长提问
            self.assertEqual(adapters._resolve_caller_session_title("codex", cx_unnamed), "")
            self.assertEqual(adapters._resolve_caller_session_title("opencode", oc_id), "OpenCode Native Title")

            # 重命名后立即同步
            with sqlite3.connect(agy_root / "conversation_summaries.db") as con:
                con.execute("UPDATE conversation_summaries SET title = ? WHERE conversation_id = ?", ("New Calendar", ag_id))
                con.commit()
            with idx_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"id": cx_id, "thread_name": "Fix dispatch titles", "updated_at": "2026-12-30T01:01:04.000Z"}) + "\n")

            self.assertEqual(adapters._resolve_caller_session_title("agy", ag_id), "New Calendar")
            self.assertEqual(adapters._resolve_caller_session_title("codex", cx_id), "Fix dispatch titles")
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_short_continuation_preserves_second_action_without_background(self) -> None:
        action = "核查订单归档流程\n并修复历史摘要回显"
        expected = "核查订单归档流程：并修复历史摘要回显"
        for suffix in ("", "。这段是额外的背景信息"):
            self.assertEqual(summary.extract_work_summary(action + suffix), (expected, expected))
        self.assertEqual(summary.extract_work_summary("核查订单归档流程\n这段是额外的背景信息")[1], "核查订单归档流程")

    def test_r9_six_entries_auto_plain_no_verbatim_full_prompt_and_keep_protocol_prompt(self) -> None:
        plain = "核对订单归档。检查异常订单重试结果。通知负责人并记录最后一条备注"
        long_title = "修复反重力与跨宿主共享输入框并发误投并补齐全部历史旧记录脱敏恢复和双环境隔离回归验收与尾部检索关键字验证完"
        self.assertEqual(len(long_title), 53)
        short_title = "工单归档核对"
        items_dir = self.home / "dispatches"
        items_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(items_dir, 0o700)
        owner = "codex:019c0000-0000-7000-8000-000000000001"
        fake_proto = SimpleNamespace(ok=True, text="OK", transport="acp", session_id="s-r9", stop_reason="end_turn", returncode=0, error=None)

        for method in ("cli", "mcp"):
            for entry in ("prepare", "send", "run"):
                target = {"prepare": f"agy:{self.sess}", "run": "opencode", "send": "cursor:iso-r9"}[entry]
                for kind, title_arg in (("auto-plain", None), ("short", short_title), ("long", long_title)):
                    before = set(items_dir.iterdir())
                    with mock.patch.object(acp_client, "execute_protocol_prompt", return_value=fake_proto), \
                         mock.patch.object(adapters, "send_macos_notification", return_value=True), \
                         mock.patch("sys.stdin", io.StringIO(plain)):
                        if method == "mcp":
                            arg = {"to": target, "from": owner}
                            if title_arg:
                                arg["title"] = title_arg
                            arg.update({"mode": "notify", "text": plain} if entry == "send" else {"wakeMode": "notify", "prompt": plain})
                            resp = _mcp_call(f"synapse_{entry}", arg)
                            self.assertFalse(resp["isError"], f"{method}-{entry}-{kind}: {resp}")
                        else:
                            args = [entry, "--from", owner, "--to", target]
                            if title_arg:
                                args += ["--title", title_arg]
                            args += (["--mode", "notify", "--text", plain] if entry == "send" else ["--wake-mode", "notify"])
                            cli.main(args)
                    diff = set(items_dir.iterdir()) - before
                    self.assertEqual(len(diff), 1)
                    rec = json.loads((diff.pop() / "task.json").read_text(encoding="utf-8"))
                    if kind == "auto-plain":
                        self.assertNotEqual(rec.get("summaryFull"), plain, f"{method}-{entry} leaked full plain prompt")
                        self.assertNotEqual(rec.get("summary"), plain, f"{method}-{entry} leaked short plain prompt")
                        self.assertIn("核对订单归档", rec.get("summaryFull", ""))
                        self.assertNotIn("最后一条备注", rec.get("summaryFull", ""))
                        if entry == "run":
                            self.assertEqual(rec.get("prompt"), plain)
                    elif kind == "short":
                        self.assertEqual(rec.get("title"), short_title)
                        self.assertEqual(rec.get("summary"), short_title)
                        self.assertEqual(rec.get("summaryFull"), short_title)
                    else:
                        self.assertEqual(rec.get("title"), long_title)
                        self.assertEqual(rec.get("summaryFull"), long_title)
                        self.assertTrue(rec.get("summary", "").endswith("…"))

    def test_r9_bind_conflicts_crlf_codex_timestamp_precision_and_opencode_coexistence(self) -> None:
        import sqlite3
        from synapse import protocol

        cx_home = self.root / "codex_r9"
        (cx_home / "sessions").mkdir(parents=True, exist_ok=True)
        cl_dir = self.root / "claude_r9"
        (cl_dir / "demo").mkdir(parents=True, exist_ok=True)
        oc_db = self.root / "opencode_r9.db"

        cx_ok = "019c0000-0000-7000-8000-00000000a001"
        cx_conf = "019c0000-0000-7000-8000-00000000a002"
        cl_ok = "cl-r9-py-ok"
        cl_conf = "cl-r9-py-conf"
        oc_legacy = "oc-r9-legacy"

        with sqlite3.connect(cx_home / "state_5.sqlite") as con:
            con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, archived INTEGER, cwd TEXT, rollout_path TEXT)")
            p_ok = cx_home / "sessions" / f"rollout-{cx_ok}.jsonl"
            p_conf = cx_home / "sessions" / f"rollout-{cx_conf}.jsonl"
            con.execute("INSERT INTO threads VALUES (?, 'RAW', 0, '/tmp', ?)", (cx_ok, str(p_ok)))
            con.execute("INSERT INTO threads VALUES (?, 'RAW', 0, '/tmp', ?)", (cx_conf, str(p_conf)))
            con.commit()

        # Codex ISO-8601 带小数秒 vs 不带小数秒排序（01:01:04.100Z 晚于 01:01:04Z）
        (cx_home / "session_index.jsonl").write_text(
            "\n".join([
                json.dumps({"id": cx_ok, "thread_name": "New name", "updated_at": "2026-12-30T01:01:04.100Z"}),
                json.dumps({"id": cx_ok, "thread_name": "Older name", "updated_at": "2026-12-30T01:01:04Z"}),
            ]) + "\n",
            encoding="utf-8",
        )

        # OpenCode session_v2 与 session 共存且目标仅在旧表
        with sqlite3.connect(oc_db) as con:
            con.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, title TEXT, time_archived INTEGER)")
            con.execute("CREATE TABLE session (id TEXT PRIMARY KEY, title TEXT, time_archived INTEGER)")
            con.execute("INSERT INTO session VALUES (?, 'Legacy OpenCode', NULL)", (oc_legacy,))
            con.commit()

        with mock.patch.dict(
            os.environ,
            {
                "CODEX_HOME": str(cx_home),
                "CLAUDE_PROJECTS_DIR": str(cl_dir),
                "OPENCODE_DB_PATH": str(oc_db),
            },
            clear=False,
        ):
            self.assertEqual(adapters._resolve_caller_session_title("codex", cx_ok), "New name")
            self.assertEqual(adapters._resolve_caller_session_title("opencode", oc_legacy), "Legacy OpenCode")

            # Codex: CRLF 正常绑定成功；session_meta.id 冲突拒绝
            cx_adapter = adapters.REGISTRY.get("codex")
            for sid, path, meta_id, expect_ok in (
                (cx_ok, p_ok, cx_ok, True),
                (cx_conf, p_conf, "019c0000-0000-7000-8000-999999999999", False),
            ):
                path.write_text(json.dumps({"type": "session_meta", "payload": {"id": meta_id}}) + "\r\n", encoding="utf-8")
                base = cx_adapter.baseline(sid)
                marker = f"[synapse:{'a'*32}]\n\n"
                body = marker + "核对工单 v2.3.7"
                with path.open("ab") as f:
                    f.write((json.dumps({
                        "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": body}]},
                    }) + "\r\n").encode("utf-8"))
                task = {"targetSession": sid, "baseline": base, "marker": marker, "sha256": protocol.digest(body)}
                if expect_ok:
                    self.assertEqual(cx_adapter.bind(task)["anchor"], 2)
                else:
                    with self.assertRaises(ValueError):
                        cx_adapter.bind(task)

            # Claude: CRLF 正常绑定成功；sessionId 冲突拒绝
            cl_adapter = adapters.REGISTRY.get("claude")
            for sid, row_sid, expect_ok in ((cl_ok, cl_ok, True), (cl_conf, "cl-other", False)):
                p = cl_dir / "demo" / f"{sid}.jsonl"
                p.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "ok"}}) + "\r\n", encoding="utf-8")
                base = cl_adapter.baseline(sid)
                marker = f"[synapse:{'b'*32}]\n\n"
                body = marker + "核对工单 v2.3.7"
                with p.open("ab") as f:
                    f.write((json.dumps({
                        "type": "user", "sessionId": row_sid,
                        "message": {"role": "user", "content": [{"type": "text", "text": body}]},
                    }) + "\r\n").encode("utf-8"))
                task = {"targetSession": sid, "baseline": base, "marker": marker, "sha256": protocol.digest(body)}
                if expect_ok:
                    self.assertEqual(cl_adapter.bind(task)["anchor"], 2)
                else:
                    with self.assertRaises(ValueError):
                        cl_adapter.bind(task)


if __name__ == "__main__":
    unittest.main()
