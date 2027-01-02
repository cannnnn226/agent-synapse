"""R4 全后台投递专项自动化正反对照 E2E 套件（含全部独立复验反例回归）：
1. 终端窗格后台定向投递（WezTerm 真实隔离双窗格含 wrong_session/wrong_window/unknown_session/draft_try 反例 + 15/714 正例；
   iTerm2/Ghostty/Terminal/Wave/Warp 全安全护栏、多行草稿、前台 shell+后台 Agent、TOCTOU 切换、无 GUI、默认 agentTerminals、CLI/MCP run）
2. 原会话权威实收确认（并发 3/3 唯一归属不双签、串行迟到歧义、Barrier 跨发起会话隔离与组路由独立、末位取消不误取消组回执、
   --allow-flash 未知态/新未知错误/R3 缺字段旧任务禁重发、woken/queued 迟到收敛释放等待成员并清旧 issue、Codex 超时脱敏、ZCode/Claude 来源矛盾拦截）
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from synapse import adapters, bus, config as cfg_mod, receipt as receipt_mod, terminal_bg  # noqa: E402
from tests.test_e2e_regressions import _add_zcode_msg, _append_jsonl, _init_zcode_db, _run_cli, _run_mcp  # noqa: E402


class TestR4TerminalBgAndAuthoritativeReceipt(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="synapse-r4-")
        self.root = Path(self.tmp.name)
        self.synapse_home = self.root / "synapse-home"
        self.zcode_db = self.root / "zcode.sqlite"
        self.agy_brain = self.root / "agy-brain"
        self.claude_projects = self.root / "claude-projects"
        self.codex_home = self.root / "codex-home"
        self.agy_brain.mkdir(parents=True, exist_ok=True)
        self.claude_projects.mkdir(parents=True, exist_ok=True)
        self.codex_home.mkdir(parents=True, exist_ok=True)
        _init_zcode_db(self.zcode_db, "zc-r4", "R4 Session")

        self.fake_gui = self.root / "mock-synapse-gui"
        self.fake_gui.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.fake_gui.chmod(0o755)

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.root / "fake-home"),
                "SYNAPSE_HOME": str(self.synapse_home),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
                "SYNAPSE_GUI_BIN": str(self.fake_gui),
                "SYNAPSE_RECEIPT_TIMEOUT": "0.18",
                "ZCODE_DB_PATH": str(self.zcode_db),
                "AGY_BRAIN_DIR": str(self.agy_brain),
                "CLAUDE_PROJECTS_DIR": str(self.claude_projects),
                "CODEX_HOME": str(self.codex_home),
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def _create_agy_session(self, conv_id: str) -> Path:
        tpath = self.agy_brain / conv_id / ".system_generated/logs/transcript_full.jsonl"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        _append_jsonl(
            tpath,
            {
                "step_index": 10,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": "<USER_REQUEST>\nhistorical identical message\n</USER_REQUEST>",
            },
        )
        return tpath

    def _create_claude_session(self, sess_id: str) -> Path:
        jpath = self.claude_projects / "demo-proj" / f"{sess_id}.jsonl"
        jpath.parent.mkdir(parents=True, exist_ok=True)
        _append_jsonl(jpath, {"type": "user", "sessionId": sess_id, "message": {"role": "user", "content": "init"}})
        return jpath

    # ------------------------------------------------------------------
    # 1. WezTerm 真实隔离双窗格：正对照（15/714 字）+ 全部错投反例（0 字节）
    # ------------------------------------------------------------------
    def test_r4_wezterm_real_isolated_dual_pane_production_delivery(self) -> None:
        mux_bin = Path("/Applications/WezTerm.app/Contents/MacOS/wezterm-mux-server")
        cli_bin = Path("/Applications/WezTerm.app/Contents/MacOS/wezterm")
        if not (mux_bin.is_file() and cli_bin.is_file()):
            self.skipTest("WezTerm.app not installed")

        self._create_claude_session("one")
        self._create_claude_session("two")

        with tempfile.TemporaryDirectory(prefix="aswx-r4-", dir="/tmp") as td:
            p = Path(td).resolve()
            sock = p / "only.sock"
            cfg = p / "local.lua"
            cfg.write_text(
                'return {unix_domains={{name="only",socket_path="' + str(sock) + '",no_serve_automatically=true}},'
                'default_prog={"/usr/bin/false"},check_for_updates=false,enable_wayland=false,exit_behavior="Close"}',
                encoding="utf-8",
            )
            reader = p / "claude_mock_reader.py"
            reader.write_text(
                'import os,sys,tty,pathlib,select,time\n'
                'tty.setraw(0)\n'
                'name=pathlib.Path(sys.argv[1])\n'
                'os.write(1,b"\\x1b[?2004hClaude Code ready\\r\\n\\xe2\\x9d\\xaf \\r\\n")\n'
                'name.write_bytes(b"")\n'
                'deadline=time.time()+25\n'
                'with name.open("ab",buffering=0) as f:\n'
                ' while time.time()<deadline:\n'
                '  r,_,_=select.select([0],[],[],0.1)\n'
                '  if r:\n'
                '   b=os.read(0,4096)\n'
                '   if not b: break\n'
                '   f.write(b)\n',
                encoding="utf-8",
            )
            wenv = {
                "PATH": "/usr/bin:/bin",
                "HOME": str(p),
                "XDG_RUNTIME_DIR": str(p),
                "XDG_CONFIG_HOME": str(p),
                "XDG_DATA_HOME": str(p),
                "XDG_CACHE_HOME": str(p),
                "PWD": str(p),
                "LANG": "en_US.UTF-8",
                "TMPDIR": str(p),
            }
            server = subprocess.Popen(
                [str(mux_bin), "--config-file", str(cfg), "--cwd", str(p), "--", "/usr/bin/python3", "-I", "-B", str(reader), str(p / "one"), "--resume", "one"],
                env=wenv,
                cwd=str(p),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            try:
                for _ in range(90):
                    if sock.is_socket() and (p / "one").is_file():
                        break
                    time.sleep(0.05)
                self.assertTrue(sock.is_socket())

                def wcli(*args: str) -> str:
                    r = subprocess.run(
                        [str(cli_bin), "--config-file", str(cfg), "cli", "--prefer-mux", "--no-auto-start", *args],
                        env={**wenv, "WEZTERM_UNIX_SOCKET": str(sock)},
                        capture_output=True,
                        text=True,
                        timeout=6,
                        check=True,
                    )
                    return r.stdout

                rows = json.loads(wcli("list", "--format", "json"))
                self.assertEqual(len(rows), 1)
                one = str(rows[0]["pane_id"])
                two = wcli(
                    "split-pane", "--pane-id", one, "--right", "--cwd", str(p), "--",
                    "/usr/bin/python3", "-I", "-B", str(reader), str(p / "two"), "--resume", "two",
                ).strip()
                for _ in range(90):
                    if (p / "two").is_file():
                        break
                    time.sleep(0.05)
                time.sleep(0.18)

                before = json.loads(wcli("list", "--format", "json"))
                active_before = [str(r["pane_id"]) for r in before if r.get("is_active")]
                self.assertEqual(len(active_before), 1)
                # 窗格 one 是非活动窗格（split-pane 激活了 two），目标锁定 one
                inactive_pane = one
                out_file, other_file = p / "one", p / "two"

                with mock.patch.dict(
                    os.environ,
                    {
                        "WEZTERM_UNIX_SOCKET": str(sock),
                        "SYNAPSE_WEZTERM_CONFIG": str(cfg),
                        "SYNAPSE_WEZTERM_BIN": str(cli_bin),
                    },
                    clear=False,
                ), mock.patch.object(adapters, "send_macos_notification", return_value=True):
                    # 1a) 反例：wrong_session (claude:two -> pane one) 必须 0 字节
                    r_ws = _run_cli(["send", "--to", "claude:two", "--mode", "tui", "--app", "WezTerm", "--pane", inactive_pane, "--no-flash", "--text", "wrong-sess"])
                    self.assertEqual(r_ws["data"]["detail"], "session_mismatch")
                    self.assertEqual(out_file.stat().st_size, 0)

                    # 1b) 反例：wrong_window (显式冲突 window 不可被 pane 早退忽略) 必须 0 字节
                    r_ww = _run_mcp("synapse_send", {"to": "claude:one", "mode": "tui", "app": "WezTerm", "pane": inactive_pane, "window": "no-such-window", "noFlash": True, "text": "wrong-win"})
                    self.assertEqual(r_ww["data"]["detail"], "window_title_not_matched")
                    self.assertEqual(out_file.stat().st_size, 0)

                    # 1c) 反例：unknown_session (claude:unknown) 必须 0 字节
                    r_unk = _run_mcp("synapse_send", {"to": "claude:unknown", "mode": "tui", "app": "WezTerm", "pane": inactive_pane, "noFlash": True, "text": "unknown-sess"})
                    self.assertEqual(r_unk["data"]["detail"], "unknown_target_session")
                    self.assertEqual(out_file.stat().st_size, 0)

                    # 1d) 正例：CLI 15 字 + MCP 714 字多行中文表情，经公开入口投递到非活动窗格
                    s1 = "test-only #R415"
                    s2 = ("隔离窗格长文本🚀第一行\n第二行：零剪贴板零切窗回执" * 45)[:714]
                    r1 = _run_cli(["send", "--to", "claude:one", "--mode", "tui", "--app", "WezTerm", "--pane", inactive_pane, "--no-flash", "--text", s1])
                    self.assertEqual(r1["data"]["status"], "woken")
                    self.assertEqual(r1["data"]["wakeChannel"], "tui_bg_wezterm")
                    self.assertEqual(r1["data"]["deliveryState"], "submitted_unconfirmed")
                    self.assertFalse(r1["data"]["receiptVerified"])
                    time.sleep(0.18)

                    r2 = _run_mcp("synapse_send", {"to": "claude:one", "mode": "tui", "app": "WezTerm", "pane": inactive_pane, "noFlash": True, "text": s2})
                    self.assertEqual(r2["data"]["status"], "woken")
                    self.assertEqual(r2["data"]["wakeChannel"], "tui_bg_wezterm")
                    self.assertFalse(r2["data"]["receiptVerified"])
                    time.sleep(0.22)

                expected_wire = (
                    b"\x1b[200~" + s1.encode("utf-8") + b"\x1b[201~\r"
                    + b"\x1b[200~" + s2.encode("utf-8") + b"\x1b[201~\r"
                )
                self.assertEqual(out_file.read_bytes(), expected_wire)
                self.assertEqual(other_file.stat().st_size, 0)
                after = json.loads(wcli("list", "--format", "json"))
                self.assertEqual(active_before, [str(r["pane_id"]) for r in after if r.get("is_active")])
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait()
                if server.stderr is not None:
                    server.stderr.close()

    # ------------------------------------------------------------------
    # 2. 全终端安全护栏与路由（draft_try/多行草稿/前台shell+后台Agent/Ghostty/无GUI/默认agentTerminals/run）
    # ------------------------------------------------------------------
    def test_r4_terminal_safety_guards_all_hosts_cli_and_mcp(self) -> None:
        self._create_claude_session("s1")

        # 2a) 草稿含 try/ask 及倒数第 6 行多行草稿、空屏/不可读屏必须拦截
        self.assertEqual(terminal_bg.has_terminal_draft("Claude Code\n❯ try fixing route\n"), (True, "terminal_draft_not_empty"))
        self.assertEqual(terminal_bg.has_terminal_draft("Claude Code\n❯ line1\nline2\nline3\nline4\nline5\nline6\n"), (True, "terminal_draft_not_empty"))
        self.assertEqual(terminal_bg.has_terminal_draft(""), (True, "terminal_state_unverifiable"))
        self.assertEqual(terminal_bg.has_terminal_draft(None), (True, "terminal_state_unverifiable"))

        # 2b) 前台 shell + 后台 Agent / shell 参数带 claude 关键字 -> plain_shell_not_agent
        with mock.patch.object(
            terminal_bg,
            "_list_tty_processes_detailed",
            return_value=[
                {"stat": "S+", "foreground": True, "comm": "-zsh", "args": "-zsh -c cd /path/claude"},
                {"stat": "S", "foreground": False, "comm": "claude", "args": "claude --resume s1"},
            ],
        ):
            ok_p, reason_p = terminal_bg.verify_pane_process_state(caller_agent="claude", caller_session="s1", tty_name="/dev/ttys009")
            self.assertFalse(ok_p)
            self.assertEqual(reason_p, "plain_shell_not_agent")

        # 2c) Ghostty 即使传外部 TTY 也因 .sdef 缺 TTY 与缓冲返回 terminal_state_unverifiable
        with mock.patch.object(adapters, "send_macos_notification", return_value=True):
            r_g = _run_cli(["send", "--to", "claude:s1", "--mode", "tui", "--app", "Ghostty", "--pane", "g-1", "--tty", "/dev/ttys098", "--no-flash", "--text", "hi"])
            self.assertEqual(r_g["data"]["detail"], "terminal_state_unverifiable")

        # 2d) 无 GUI 二进制 + 默认 agentTerminals.claude=WezTerm（省略 --app）仍直走 WezTerm 后台
        cfg = cfg_mod.load_config()
        cfg["agentWakeModes"]["claude"] = "tui"
        cfg["agentTerminals"]["claude"] = "WezTerm"
        cfg_mod.save_config(cfg)

        panes = [{"pane_id": 7, "tab_id": 1, "title": "claude-tab", "tty_name": "/dev/ttys007", "foreground_process_name": "claude"}]
        sent_cmds: list[list[str]] = []

        def fake_wez(cmd: list[str], input_bytes=None, timeout=8, env=None):
            if "list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(panes).encode(), b"")
            if "get-text" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "Claude Code\n❯ \n".encode(), b"")
            if "send-text" in cmd:
                sent_cmds.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with mock.patch.object(adapters, "find_gui_bin", return_value=None), \
             mock.patch.object(terminal_bg, "_find_wezterm_bin", return_value="/mock/wezterm"), \
             mock.patch.object(terminal_bg, "_run_cmd", side_effect=fake_wez), \
             mock.patch.object(
                 terminal_bg,
                 "_list_tty_processes_detailed",
                 return_value=[{"stat": "S+", "foreground": True, "comm": "claude", "args": "claude --resume s1", "argv": ["claude", "--resume", "s1"]}],
             ):
            r_nogui = _run_cli(["send", "--to", "claude:s1", "--mode", "tui", "--pane", "7", "--no-flash", "--text", "no-gui-ok"])
            self.assertEqual(r_nogui["data"]["status"], "woken")
            self.assertEqual(r_nogui["data"]["wakeChannel"], "tui_bg_wezterm")
            self.assertEqual(len(sent_cmds), 2)

        # 2e) TOCTOU：正文写入后、回车前前台切回 shell -> 中止不发回车，返回 submit_unconfirmed
        call_stage = {"n": 0}
        sent_toctou: list[list[str]] = []

        def toctou_procs(_tty: str):
            call_stage["n"] += 1
            if call_stage["n"] <= 2:
                return [{"stat": "S+", "foreground": True, "comm": "claude", "args": "claude --resume s1", "argv": ["claude", "--resume", "s1"]}]
            return [{"stat": "S+", "foreground": True, "comm": "zsh", "args": "-zsh"}]

        def fake_wez_toctou(cmd: list[str], input_bytes=None, timeout=8, env=None):
            if "list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(panes).encode(), b"")
            if "get-text" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "Claude Code\n❯ \n".encode(), b"")
            if "send-text" in cmd:
                sent_toctou.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with mock.patch.object(terminal_bg, "_find_wezterm_bin", return_value="/mock/wezterm"), \
             mock.patch.object(terminal_bg, "_run_cmd", side_effect=fake_wez_toctou), \
             mock.patch.object(terminal_bg, "_list_tty_processes_detailed", side_effect=toctou_procs), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            r_toc = _run_cli(["send", "--to", "claude:s1", "--mode", "tui", "--app", "WezTerm", "--pane", "7", "--no-flash", "--text", "hi"])
            self.assertEqual(r_toc["data"]["detail"], "submit_unconfirmed")
            self.assertEqual(len(sent_toctou), 1)  # 仅发了正文，未发回车

        # 2f) CLI / MCP run 支持 wakeMode=tui 及 callerPane/callerApp 透传
        with mock.patch.object(bus.subprocess, "Popen") as mock_popen:
            r_run_mcp = _run_mcp(
                "synapse_run",
                {
                    "to": "opencode",
                    "prompt": "hello",
                    "from": "claude:s1",
                    "wakeMode": "tui",
                    "callerApp": "WezTerm",
                    "callerPane": "7",
                    "background": True,
                    "noFlash": True,
                },
            )
            self.assertFalse(r_run_mcp["isError"])
            t_rec = bus.load_task(r_run_mcp["data"]["task"])
            self.assertEqual(t_rec["callerApp"], "WezTerm")
            self.assertEqual(t_rec["callerPane"], "7")
            self.assertEqual(mock_popen.call_count, 1)

    # ------------------------------------------------------------------
    # 3. 回执唯一归属、并发/串行歧义、未知态禁重发、R3 旧任务、Barrier 发起方隔离、超时脱敏
    # ------------------------------------------------------------------
    def test_r4_authoritative_receipt_uniqueness_barrier_and_anti_resend(self) -> None:
        tpath = self._create_agy_session("agy-r4-orig")

        # 3a) 并发同文：CLI 与 MCP 同时发送同文，仅追加 1 条原会话事件 -> 严禁签发两份 delivered_verified
        barrier = threading.Barrier(2)
        appended = {"done": False}
        lock = threading.Lock()

        def concurrent_bg_send(cmd, **kw):
            barrier.wait(timeout=8)
            with lock:
                if not appended["done"]:
                    appended["done"] = True
                    _append_jsonl(
                        tpath,
                        {
                            "step_index": 15,
                            "type": "USER_INPUT",
                            "source": "USER_EXPLICIT",
                            "status": "DONE",
                            "content": "<USER_REQUEST>\nconcurrent same text\n</USER_REQUEST>",
                        },
                    )
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "detail": "skylight_zero_raise_verified"}), "")

        out_pair: list[dict] = []
        with mock.patch.object(adapters, "_run", side_effect=concurrent_bg_send):
            t1 = threading.Thread(
                target=lambda: out_pair.append(
                    _run_cli(["send", "--to", "agy:agy-r4-orig", "--mode", "app", "--window", "R4", "--no-flash", "--text", "concurrent same text"])["data"]
                )
            )
            t2 = threading.Thread(
                target=lambda: out_pair.append(
                    _run_mcp("synapse_send", {"to": "agy:agy-r4-orig", "mode": "app", "window": "R4", "noFlash": True, "text": "concurrent same text"})["data"]
                )
            )
            t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(len(out_pair), 2, f"expected 2 concurrent outputs: {out_pair!r}")
        self.assertTrue(all("error" not in r for r in out_pair), f"unexpected concurrent error: {out_pair!r}")
        verified_cnt = sum(1 for r in out_pair if r.get("receiptVerified") is True)
        self.assertEqual(verified_cnt, 0, f"unexpected verified receipt in concurrent same-text pair: {out_pair!r}")
        self.assertTrue(
            all(r.get("receiptDetail") == "ambiguous_concurrent_or_serial_receipt" for r in out_pair),
            f"unexpected receiptDetail in concurrent same-text pair: {out_pair!r}",
        )

        # 3b) 同名 Barrier 跨发起会话隔离：A 建组，B 复用同名组 -> group_caller_mismatch
        self._create_agy_session("agy-other")
        p_a = _run_cli(["prepare", "--from", "agy:agy-r4-orig", "--to", "zcode:zc-r4", "--group", "g-iso", "--group-size", "2"], stdin_text="task a")
        self.assertEqual(p_a["code"], 0)
        p_b = _run_mcp("synapse_prepare", {"from": "agy:agy-other", "to": "zcode:zc-r4", "group": "g-iso", "groupSize": 2, "prompt": "task b"})
        self.assertTrue(p_b["isError"])
        self.assertEqual(p_b["data"]["error"], "group_caller_mismatch")

        # 3c) bg-send 超时禁止 wake-retry 自动补发；preflight_react_requires_active_window 即使未带 --no-flash 也直接写前退避、零 --allow-flash
        prep = _run_cli(
            ["prepare", "--from", "agy:agy-r4-orig", "--to", "zcode:zc-r4", "--wake-mode", "app", "--caller-window", "R4"],
            stdin_text="check bg timeout",
        )
        tid = prep["data"]["task"]
        task = bus.load_task(tid)
        task.update({"event": "stop", "binding": {"anchor": 1, "message": "msg_1"}, "replySequence": 2, "minIdleSeconds": 0.0})
        bus.save_task(task, "done")

        bg_timeout_calls: list[list[str]] = []

        def fake_bg_timeout(cmd, **kw):
            bg_timeout_calls.append(list(cmd))
            raise subprocess.TimeoutExpired(cmd, 10)

        with mock.patch.object(adapters, "_run", side_effect=fake_bg_timeout), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            res_ft = bus._deliver_wake(bus.load_task(tid))
            self.assertEqual(res_ft["deliveryState"], "submitted_unconfirmed")
            self.assertFalse(res_ft["autoResendAllowed"])
            self.assertEqual(len(bg_timeout_calls), 1)
            self.assertEqual(bg_timeout_calls[0][1], "bg-send")
            r_retry_blk = _run_mcp("synapse_wake_retry", {"task": tid})
            self.assertEqual(len(bg_timeout_calls), 1)
            self.assertEqual(r_retry_blk["data"].get("wakeIssue"), "auto_resend_blocked_unknown_state")

        react_calls: list[list[str]] = []
        with mock.patch.object(adapters, "_run", side_effect=lambda c, **kw: react_calls.append(list(c)) or subprocess.CompletedProcess(c, 1, json.dumps({"ok": False, "detail": "preflight_react_requires_active_window"}), "")), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            r_react = _run_cli(["send", "--to", "agy:agy-r4-orig", "--mode", "app", "--window", "R4", "--text", "no second flash"])
        self.assertEqual(r_react["data"]["deliveryState"], "deferred")
        self.assertEqual(r_react["data"]["receiptDetail"], "preflight_react_requires_active_window")
        self.assertEqual([c[1] for c in react_calls], ["bg-send"])
        self.assertFalse(any("--allow-flash" in c for c in react_calls))

        # 3d) 旧格式 R3 任务（无 autoResendAllowed，detail=rpc_response_lost）-> 禁止重发
        r3_tid = "a3000000" + "0" * 24
        r3_dir = self.synapse_home / "dispatches" / r3_tid
        r3_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(r3_dir, 0o700)
        bus.save_task(
            {
                "task": r3_tid,
                "callerAgent": "agy",
                "callerSession": "agy-r4-orig",
                "targetAgent": "zcode",
                "targetSession": "zc-r4",
                "wakeMode": "app",
                "callerApp": "Antigravity",
                "callerWindow": "R4",
                "noFlash": True,
                "detail": "rpc_response_lost",
                "event": "stop",
                "binding": {"anchor": 1},
                "replySequence": 2,
            },
            "deferred_no_flash",
        )
        with mock.patch.object(adapters, "wake_caller") as mock_wake:
            r_r3 = _run_cli(["wake-retry", r3_tid])
            self.assertEqual(mock_wake.call_count, 0)
            self.assertEqual(r_r3["data"].get("wakeIssue"), "auto_resend_blocked_unknown_state")

        # 3e) woken + submitted_unconfirmed 与 Barrier 迟到实收：wake-retry 可达、释放 barrier_waiting 兄弟并清旧 wakeIssue
        p1 = _run_cli(["prepare", "--from", "agy:agy-r4-orig", "--to", "zcode:zc-r4", "--group", "g-late", "--group-size", "2", "--wake-mode", "app", "--caller-window", "R4", "--no-flash"], stdin_text="m1")
        p2 = _run_cli(["prepare", "--from", "agy:agy-r4-orig", "--to", "zcode:zc-r4", "--group", "g-late", "--group-size", "2", "--wake-mode", "app", "--caller-window", "R4", "--no-flash"], stdin_text="m2")
        t1_id, t2_id = p1["data"]["task"], p2["data"]["task"]
        for tid_x in (t1_id, t2_id):
            tx = bus.load_task(tid_x)
            tx.update({"event": "stop", "binding": {"anchor": 1}, "replySequence": 2})
            bus.save_task(tx, "done")
        bus._record_barrier_member_and_maybe_wake(bus.load_task(t1_id), member_status="done")
        self.assertEqual(bus.load_task(t1_id)["status"], "barrier_waiting")

        with mock.patch.object(adapters, "_run", return_value=subprocess.CompletedProcess(["gui"], 1, json.dumps({"ok": False, "detail": "submit_unconfirmed_skylight_cleared"}), "")), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            bus._record_barrier_member_and_maybe_wake(bus.load_task(t2_id), member_status="done")
        saved_gmsg = bus.load_task(t2_id)["lastWakeMessage"]
        _append_jsonl(
            tpath,
            {
                "step_index": 25,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": f"<USER_REQUEST>\n{saved_gmsg}\n</USER_REQUEST>",
            },
        )
        r_conv = _run_cli(["wake-retry", t2_id])
        self.assertEqual(r_conv["data"]["deliveryState"], "delivered_verified")
        self.assertTrue(r_conv["data"]["receiptVerified"])
        self.assertNotIn("wakeIssue", r_conv["data"])
        self.assertEqual(bus.load_task(t1_id)["status"], "done")

        # 3f) Codex queue 超时脱敏（不回显整条命令或正文）
        secret_body = "SUPER_SECRET_BODY_DO_NOT_ECHO"
        with mock.patch.object(shutil, "which", return_value="/mock/codex"), \
             mock.patch.object(adapters, "_run", side_effect=[
                 subprocess.CompletedProcess(["codex"], 0, "", ""),
                 subprocess.TimeoutExpired(["codex", "queue", "--message", secret_body], 30),
             ]):
            r_to_mcp = _run_mcp("synapse_send", {"to": "codex:22222222-2222-2222-2222-222222222222", "mode": "cli", "text": secret_body})
            self.assertFalse(r_to_mcp["isError"])
            self.assertEqual(r_to_mcp["data"]["receiptDetail"], "codex_queue_timeout")
            self.assertNotIn(secret_body, json.dumps(r_to_mcp))

        # 3g) 来源矛盾拦截：Claude 显式不同 sessionId 拒绝计作本会话实收
        c_path = self._create_claude_session("cl-orig")
        base_c = receipt_mod.capture_session_baseline("claude", "cl-orig", adapters)
        _append_jsonl(c_path, {"type": "user", "sessionId": "cl-other", "message": {"role": "user", "content": "mismatch sid"}})
        scan_c = receipt_mod.find_authoritative_matches("claude", "cl-orig", base_c, "mismatch sid", adapters)
        self.assertEqual(scan_c["count"], 0)

    # ------------------------------------------------------------------
    # 4. R4b 优先项：组内禁切窗绝不被覆盖、历史同文/重复/晚到重复、大小写同文件、终端参数冲突与草稿
    # ------------------------------------------------------------------
    def test_r4b_group_no_flash_sticky_and_receipt_regression_guards(self) -> None:
        tpath = self._create_agy_session("agy-r4b-orig")

        # 4a) 组内首位 noFlash=False、末位 noFlash=True -> 整组严禁 wait-idle / --allow-flash / 前台操作
        p1 = _run_cli(["prepare", "--from", "agy:agy-r4b-orig", "--to", "zcode:zc-r4", "--group", "g-nf", "--group-size", "2", "--wake-mode", "app", "--caller-window", "R4B"], stdin_text="first")
        p2 = _run_mcp("synapse_prepare", {"from": "agy:agy-r4b-orig", "to": "zcode:zc-r4", "group": "g-nf", "groupSize": 2, "wakeMode": "app", "callerWindow": "R4B", "noFlash": True, "prompt": "last"})
        t1_id, t2_id = p1["data"]["task"], p2["data"]["task"]
        for tid_x in (t1_id, t2_id):
            tx = bus.load_task(tid_x)
            tx.update({"event": "stop", "binding": {"anchor": 1}, "replySequence": 2})
            bus.save_task(tx, "done")
        bus._record_barrier_member_and_maybe_wake(bus.load_task(t1_id), member_status="done")

        seen_cmds: list[list[str]] = []

        def fake_react_bg(cmd, **kw):
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, json.dumps({"ok": False, "detail": "react_requires_active_window"}), "")

        with mock.patch.object(adapters, "_run", side_effect=fake_react_bg), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            bus._record_barrier_member_and_maybe_wake(bus.load_task(t2_id), member_status="done")
        self.assertTrue(bus.load_task(t2_id)["noFlash"])
        self.assertEqual(bus.load_task(t2_id)["status"], "deferred_no_flash")
        self.assertFalse(any("wait-idle" in c or "--allow-flash" in c or "focus" in c for c in seen_cmds))

        # 4b) 已完成组禁止继续接收第 3 个成员（group_already_completed）
        gfile = bus.group_folder("g-nf") / "group.json"
        gdata = json.loads(gfile.read_text(encoding="utf-8"))
        gdata["woken"] = True
        gfile.write_text(json.dumps(gdata), encoding="utf-8")
        p3 = _run_mcp("synapse_prepare", {"from": "agy:agy-r4b-orig", "to": "zcode:zc-r4", "group": "g-nf", "groupSize": 2, "prompt": "extra"})
        self.assertTrue(p3["isError"])
        self.assertEqual(p3["data"]["error"], "group_already_completed")

        # 4c) 历史同文免疫 + 同轮多条重复拦截（独立临时会话，防变异回退）
        h_path = self._create_agy_session("agy-r4b-hist")
        with mock.patch.object(adapters, "_run", return_value=subprocess.CompletedProcess(["gui"], 0, json.dumps({"ok": True, "detail": "skylight_zero_raise_verified"}), "")), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            r_hist = _run_cli(["send", "--to", "agy:agy-r4b-hist", "--mode", "app", "--window", "R4B", "--no-flash", "--text", "historical identical message"])
            self.assertEqual(r_hist["data"]["deliveryState"], "submitted_unconfirmed")
            self.assertFalse(r_hist["data"]["receiptVerified"])

        d_path = self._create_agy_session("agy-r4b-dup")

        def dup_send(cmd, **kw):
            for st in (20, 21):
                _append_jsonl(d_path, {"step_index": st, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>\ndup-check\n</USER_REQUEST>"})
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "detail": "skylight_zero_raise_verified"}), "")

        with mock.patch.object(adapters, "_run", side_effect=dup_send):
            r_dup = _run_cli(["send", "--to", "agy:agy-r4b-dup", "--mode", "app", "--window", "R4B", "--no-flash", "--text", "dup-check"])
            self.assertFalse(r_dup["data"]["receiptVerified"])
            self.assertEqual(r_dup["data"]["receiptDetail"], "duplicate_receipt_detected")

        # 4d) late_duplicate：首次确认后补入未认领同文第二条 -> wake-retry 检出 late_duplicate_detected
        l_path = self._create_agy_session("agy-r4b-late-dup")
        lp = _run_cli(["prepare", "--from", "agy:agy-r4b-late-dup", "--to", "zcode:zc-r4", "--wake-mode", "app", "--caller-window", "R4B", "--no-flash"], stdin_text="ld")
        ltid = lp["data"]["task"]
        lt = bus.load_task(ltid)
        lt.update({"event": "stop", "binding": {"anchor": 1}, "replySequence": 2})
        bus.save_task(lt, "done")

        def send_once(cmd, **kw):
            msg = cmd[cmd.index("--text") + 1]
            _append_jsonl(l_path, {"step_index": 30, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": f"<USER_REQUEST>\n{msg}\n</USER_REQUEST>"})
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "detail": "skylight_zero_raise_verified"}), "")

        with mock.patch.object(adapters, "_run", side_effect=send_once):
            r_first = bus._deliver_wake(bus.load_task(ltid))
            self.assertTrue(r_first["receiptVerified"])
        # 补入未认领的第二条同文事件
        saved_m = bus.load_task(ltid)["lastWakeMessage"]
        _append_jsonl(l_path, {"step_index": 31, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": f"<USER_REQUEST>\n{saved_m}\n</USER_REQUEST>"})
        r_ld = _run_cli(["wake-retry", ltid])
        self.assertFalse(r_ld["data"]["receiptVerified"])
        self.assertEqual(r_ld["data"]["receiptDetail"], "late_duplicate_detected")

        # 4e) 大小写不敏感同文件不双签（macOS APFS/HFS+）
        c_path = self._create_agy_session("agy-case-test")
        upper_path = self.agy_brain / "AGY-CASE-TEST" / ".system_generated/logs/transcript_full.jsonl"
        if upper_path.exists() and os.path.samefile(c_path, upper_path):
            b1 = receipt_mod.capture_session_baseline("agy", "agy-case-test", adapters)
            b2 = receipt_mod.capture_session_baseline("agy", "AGY-CASE-TEST", adapters)
            self.assertEqual(b1["storeId"], b2["storeId"])

        # 4f) 旧 R4 autoResendAllowed=true + transport_uncertain 仍禁止重发
        r4_tid = "b4000000" + "0" * 24
        r4_dir = self.synapse_home / "dispatches" / r4_tid
        r4_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(r4_dir, 0o700)
        bus.save_task(
            {
                "task": r4_tid,
                "callerAgent": "agy",
                "callerSession": "agy-r4b-orig",
                "targetAgent": "zcode",
                "targetSession": "zc-r4",
                "wakeMode": "app",
                "callerApp": "Antigravity",
                "callerWindow": "R4B",
                "noFlash": True,
                "detail": "transport_uncertain",
                "autoResendAllowed": True,
                "event": "stop",
                "binding": {"anchor": 1},
                "replySequence": 2,
            },
            "deferred_no_flash",
        )
        with mock.patch.object(adapters, "wake_caller") as mock_w:
            r_r4 = _run_cli(["wake-retry", r4_tid])
            self.assertEqual(mock_w.call_count, 0)
            self.assertEqual(r_r4["data"].get("wakeIssue"), "auto_resend_blocked_unknown_state")

        # 4g) 终端参数冲突（--resume one --note sample --resume two）、空首行多行草稿、37 行无提示符草稿
        ids, conflict = terminal_bg._extract_session_ids_from_args("python3 claude_mock_reader.py --resume one --note sample --resume two")
        self.assertTrue(conflict)
        self.assertEqual(terminal_bg.has_terminal_draft("Claude Code\n❯ \n  pending task\n"), (True, "terminal_draft_not_empty"))
        self.assertEqual(terminal_bg.has_terminal_draft("\n".join(f"line{i}" for i in range(12, 38))), (True, "terminal_state_unverifiable"))

    # ------------------------------------------------------------------
    # 5. R4c 一次性返工回归：旧组升级禁切窗、旧混组跨会话拦截、跨版本旧账本/在途去重、
    #    末位失败解除草稿重试、组状态同步、终端参数顺序/回车前草稿/Apple 二次枚举/Wave-Warp 默认禁前台、
    #    以及可信原会话纯后台通道（CLI + MCP 绑定/投递/撤销/只读复查）
    # ------------------------------------------------------------------
    def test_r4c_legacy_upgrade_terminal_races_and_bound_original_session(self) -> None:
        from synapse import bound_session

        # 5a) 真实旧版写盘三人组 [false, true, false]（group.json 无成员 noFlash 且顶层 false）：升级后末位完成与重试均锁定 --no-flash
        self._create_agy_session("agy-r4c-leg")
        (self.synapse_home / "dispatches").mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.synapse_home / "dispatches", 0o700)
        gid_leg = "grp-r4c-legacy-nf"
        t1, t2, t3 = "c1" + "0" * 30, "c2" + "0" * 30, "c3" + "0" * 30
        for tid, nf, st in ((t1, False, "barrier_waiting"), (t2, True, "barrier_waiting"), (t3, False, "working")):
            td = self.synapse_home / "dispatches" / tid
            td.mkdir(parents=True, exist_ok=True)
            os.chmod(td, 0o700)
            bus.save_task(
                {
                    "task": tid,
                    "callerAgent": "agy",
                    "callerSession": "agy-r4c-leg",
                    "targetAgent": "zcode",
                    "targetSession": f"zc-{tid[:2]}",
                    "wakeMode": "app",
                    "callerApp": "Antigravity",
                    "callerWindow": "LegacyWin",
                    "noFlash": nf,
                    "groupId": gid_leg,
                    "groupSize": 3,
                    "event": "stop" if st == "barrier_waiting" else None,
                    "binding": {"anchor": 1},
                    "replySequence": 2,
                },
                st,
            )
        gdir = bus.group_folder(gid_leg)
        (gdir / "group.json").write_text(
            json.dumps(
                {
                    "groupId": gid_leg,
                    "groupSize": 3,
                    "caller": "agy:agy-r4c-leg",
                    "noFlash": False,
                    "woken": False,
                    "tasks": {
                        t1: {"target": "zcode:zc-c1", "status": "done", "event": "stop"},
                        t2: {"target": "zcode:zc-c2", "status": "done", "event": "stop"},
                        t3: {"target": "zcode:zc-c3", "status": "working", "event": None},
                    },
                }
            ),
            encoding="utf-8",
        )
        gui_cmds: list[list[str]] = []

        def fake_bg_reject(cmd: list[str], timeout: int = 30):
            gui_cmds.append(list(cmd))
            return subprocess.CompletedProcess(
                cmd, 1, stdout=json.dumps({"ok": False, "action": "bg-send", "detail": "preflight_react_requires_active_window"}), stderr=""
            )

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=fake_bg_reject), \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            t3_obj = bus.load_task(t3)
            t3_obj["event"] = "stop"
            bus._record_barrier_member_and_maybe_wake(t3_obj, member_status="done")
            _run_cli(["wake-retry", t3])
        self.assertGreaterEqual(len(gui_cmds), 2)
        for c in gui_cmds:
            self.assertEqual(c[1], "bg-send")
            self.assertIn("--no-flash", c)
            self.assertNotIn("--allow-flash", c)
        self.assertTrue(bus.group_status(gid_leg)["noFlash"])
        self.assertFalse(bus.group_status(gid_leg)["woken"])

        # 5b) 旧版混合发起方组（A 建组、B 混入，逆序完成与重试）均返回 group_caller_mismatch 且零外发
        gid_mix = "grp-r4c-old-mix"
        ma, mb = "d1" + "0" * 30, "d2" + "0" * 30
        for tid, caller in ((ma, "agy-a"), (mb, "agy-b")):
            td = self.synapse_home / "dispatches" / tid
            td.mkdir(parents=True, exist_ok=True)
            os.chmod(td, 0o700)
            bus.save_task(
                {
                    "task": tid,
                    "callerAgent": "agy",
                    "callerSession": caller,
                    "targetAgent": "zcode",
                    "targetSession": f"zc-{tid[:2]}",
                    "wakeMode": "app",
                    "callerApp": "Antigravity",
                    "groupId": gid_mix,
                    "groupSize": 2,
                    "event": "stop",
                    "binding": {"anchor": 1},
                    "replySequence": 2,
                },
                "barrier_waiting" if tid == mb else "working",
            )
        (bus.group_folder(gid_mix) / "group.json").write_text(
            json.dumps(
                {
                    "groupId": gid_mix,
                    "groupSize": 2,
                    "caller": "agy:agy-a",
                    "woken": False,
                    "tasks": {
                        ma: {"target": "zcode:zc-d1", "status": "working", "event": None},
                        mb: {"target": "zcode:zc-d2", "status": "done", "event": "stop"},
                    },
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(adapters, "wake_caller") as mock_mix_wake:
            bus._record_barrier_member_and_maybe_wake(bus.load_task(ma), member_status="done")
            self.assertEqual(mock_mix_wake.call_count, 0)
            self.assertEqual(bus.status_of(ma)["detail"], "group_caller_mismatch")

        # 5c) 旧在途记录（无 storeId）与旧文件名大小写别名账本键，跨版本不能重复签收
        leg_path = self._create_agy_session("agy-r4c-alias")
        leg_base = receipt_mod.capture_session_baseline("agy", "agy-r4c-alias", adapters)
        msg_dup = "R4C_LEGACY_CLAIM_UNIQUE"
        _append_jsonl(leg_path, {"step": 23, "type": "user_input", "text": msg_dup})
        # 注入旧格式账本键（大小写别名）
        cpath = receipt_mod._ledger_dir() / "receipt_claims.json"
        cpath.parent.mkdir(parents=True, exist_ok=True)
        cpath.write_text(json.dumps({"agy:AGY-R4C-ALIAS:23": "old-send-claim"}), encoding="utf-8")
        out_alias, _ = receipt_mod.claim_unique_anchor("new-task-claim", "agy", "agy-r4c-alias", receipt_mod.digest(msg_dup), [23], baseline_info=leg_base)
        self.assertEqual(out_alias, "none")
        # 注入旧格式在途记录（无 storeId）
        _append_jsonl(leg_path, {"step": 24, "type": "user_input", "text": msg_dup})
        ipath = receipt_mod._ledger_dir() / "receipt_inflight.json"
        ipath.write_text(json.dumps({"old-inflight": {"agent": "agy", "session": "agy-r4c-alias", "sha256": receipt_mod.digest(msg_dup), "ts": time.time()}}), encoding="utf-8")
        out_inf, _ = receipt_mod.claim_unique_anchor("second-req", "agy", "agy-r4c-alias", receipt_mod.digest(msg_dup), [24], baseline_info=leg_base)
        self.assertEqual(out_inf, "ambiguous")

        # 5d) 末位执行失败（executionIssue=test_failure, rc=11）被草稿拦截后，解除草稿重试成功且同步 group-status
        gid_err = "grp-r4c-draft-err"
        ea, eb = "e1" + "0" * 30, "e2" + "0" * 30
        for tid, st, ev, extra in (
            (ea, "barrier_waiting", "stop", {}),
            (eb, "deferred_draft", "error", {"executionIssue": "test_failure", "issue": "test_failure", "returncode": 11, "detail": "preflight_draft_not_empty", "autoResendAllowed": True}),
        ):
            td = self.synapse_home / "dispatches" / tid
            td.mkdir(parents=True, exist_ok=True)
            os.chmod(td, 0o700)
            bus.save_task(
                {
                    "task": tid,
                    "callerAgent": "agy",
                    "callerSession": "agy-r4c-leg",
                    "targetAgent": "zcode",
                    "targetSession": f"zc-{tid[:2]}",
                    "wakeMode": "notify",
                    "groupId": gid_err,
                    "groupSize": 2,
                    "event": ev,
                    "binding": {"anchor": 1},
                    "replySequence": 2,
                    **extra,
                },
                st,
            )
        (bus.group_folder(gid_err) / "group.json").write_text(
            json.dumps(
                {
                    "groupId": gid_err,
                    "groupSize": 2,
                    "caller": "agy:agy-r4c-leg",
                    "woken": False,
                    "wakeDelivered": False,
                    "deliveryStatus": "deferred_draft",
                    "tasks": {
                        ea: {"target": "zcode:zc-e1", "status": "done", "event": "stop"},
                        eb: {"target": "zcode:zc-e2", "status": "error", "event": "error", "executionIssue": "test_failure"},
                    },
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(adapters, "send_macos_notification", return_value=True):
            r_err = _run_cli(["wake-retry", eb])
        self.assertEqual(r_err["code"], 0)
        self.assertEqual(r_err["data"]["status"], "error")
        self.assertEqual(r_err["data"]["executionIssue"], "test_failure")
        self.assertEqual(r_err["data"]["returncode"], 11)
        self.assertEqual(bus.status_of(ea)["status"], "done")
        gs = bus.group_status(gid_err)
        self.assertTrue(gs["woken"])
        self.assertFalse(gs["wakeDelivered"])
        self.assertEqual(gs["deliveryState"], "notified")
        self.assertFalse(gs["receiptVerified"])

        # 5e) 终端参数顺序（备注含 `--` 在前）、回车前草稿变化（draft_before_enter）、Wave/Warp 未知会话默认模式零前台调用
        ids_ord, conf_ord = terminal_bg._extract_session_ids_from_args("python3 claude_mock_reader.py --note sample --resume two -- --resume one")
        self.assertTrue(conf_ord)
        ids_kern, conf_kern = terminal_bg._extract_session_ids_from_argv(["python3", "claude_mock_reader.py", "--note", "sample --resume two --", "--resume", "one"])
        self.assertEqual(ids_kern, ["one"])
        self.assertFalse(conf_kern)
        ok_post, post_r = terminal_bg._verify_post_payload_screen("Claude Code\n❯ concurrently changed draft\n", "hello world")
        self.assertFalse(ok_post)
        self.assertEqual(post_r, "draft_changed_before_enter")
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run") as mock_gui, \
             mock.patch.object(adapters, "send_macos_notification", return_value=True):
            for host_app in ("Wave", "Warp"):
                r_un = _run_cli(["send", "--to", "claude:nonexistent-r4c", "--mode", "tui", "--app", host_app, "--window", "W1", "--text", "hi"])
                self.assertEqual(r_un["data"]["detail"], "unknown_target_session")
            self.assertEqual(mock_gui.call_count, 0)

        # 5f) 可信原会话纯后台通道（CLI + MCP：登记 / 发送 / 撤销 / 只读复查 / 未绑定拒绝）
        fake_msgs: list[dict[str, Any]] = []
        fake_inbox: list[dict[str, Any]] = []
        post_count = 0

        def fake_opencode_api(route: str, body: Optional[dict[str, Any]] = None):
            nonlocal post_count
            if route == "session/ses_r4c001":
                return {"id": "ses_r4c001", "projectID": "proj_1", "location": {"directory": "/tmp/ws1"}}
            if route == "session/ses_r4c001/inbox":
                return list(fake_inbox)
            if route == "session/ses_r4c001/message":
                return list(fake_msgs)
            if route.startswith("session/ses_r4c001/message/"):
                mid = route.rsplit("/", 1)[-1]
                return next((m for m in fake_msgs if m["id"] == mid), {})
            if route == "session/ses_r4c001/prompt" and isinstance(body, dict):
                post_count += 1
                mid = body["id"]
                ev = {"id": mid, "type": "user", "sessionID": "ses_r4c001", "text": body["text"], "payload": {"text": body["text"]}}
                fake_msgs.append(ev)
                return ev
            raise RuntimeError("unexpected_route")

        with mock.patch.object(bound_session, "_make_http_api", return_value=fake_opencode_api):
            b_cli = _run_cli([
                "bind-session", "--to", "opencode:ses_r4c001",
                "--server-url", "http://127.0.0.1:41999",
                "--project", "proj_1", "--directory", "/tmp/ws1",
                "--host", "ghostty", "--tty", "/dev/ttys099",
            ])
            self.assertEqual(b_cli["code"], 0)
            self.assertEqual(b_cli["data"]["agent"], "opencode")

            s_cli = _run_cli(["send", "--to", "opencode:ses_r4c001", "--mode", "tui", "--app", "Ghostty", "--tty", "/dev/ttys099", "--text", "R4C_BOUND_OK"])
            self.assertEqual(s_cli["code"], 0)
            self.assertTrue(s_cli["data"]["receiptVerified"])
            self.assertEqual(s_cli["data"]["deliveryState"], "delivered_verified")
            self.assertEqual(post_count, 1)

            # 显式指定未绑定标签页（CLI + MCP）：零发送
            s_tab_cli = _run_cli(["send", "--to", "opencode:ses_r4c001", "--mode", "tui", "--app", "Ghostty", "--tty", "/dev/ttys099", "--tab", "tab-unbound", "--text", "BLOCK_TAB"])
            self.assertEqual(s_tab_cli["data"]["status"], "deferred_window_mismatch")
            self.assertEqual(s_tab_cli["data"]["receiptDetail"], "bound_locator_mismatch")
            self.assertFalse(s_tab_cli["data"]["receiptVerified"])
            s_tab_mcp = _run_mcp("synapse_send", {"to": "opencode:ses_r4c001", "mode": "tui", "app": "Ghostty", "tty": "/dev/ttys099", "tab": "tab-unbound", "text": "BLOCK_TAB"})
            self.assertEqual(s_tab_mcp["data"]["status"], "deferred_window_mismatch")
            self.assertEqual(s_tab_mcp["data"]["receiptDetail"], "bound_locator_mismatch")
            self.assertFalse(s_tab_mcp["data"]["receiptVerified"])
            self.assertEqual(post_count, 1)

            # 显式指定不匹配的标签页（直接验证 _binding_locator_matches）：返回 False
            self.assertFalse(bound_session._binding_locator_matches({"tab": "tab-1", "tty": "/dev/ttys099"}, {"callerTab": "tab-2", "callerTty": "/dev/ttys099"}))
            self.assertTrue(bound_session._binding_locator_matches({"tab": "tab-1", "tty": "/dev/ttys099"}, {"callerTab": "tab-1", "callerTty": "/dev/ttys099"}))

            # 只读复查（不增 POST）
            rc_mcp = _run_mcp("synapse_bound_recheck", {"to": "opencode:ses_r4c001", "requestId": s_cli["data"]["requestId"], "text": "R4C_BOUND_OK"})
            self.assertFalse(rc_mcp["isError"])
            self.assertTrue(rc_mcp["data"]["receiptVerified"])
            self.assertEqual(post_count, 1)

            # 撤销后禁止发送（零 POST）
            ub_mcp = _run_mcp("synapse_unbind_session", {"to": "opencode:ses_r4c001"})
            self.assertFalse(ub_mcp["isError"])
            s_after_rev = _run_mcp("synapse_send", {"to": "opencode:ses_r4c001", "mode": "tui", "app": "Ghostty", "text": "SHOULD_BLOCK"})
            self.assertEqual(s_after_rev["data"]["deliveryState"], "binding_revoked")
            self.assertEqual(post_count, 1)

            # 未绑定会话拒绝（零 POST）
            s_unbound = _run_mcp("synapse_send", {"to": "opencode:ses_unbound999", "mode": "tui", "app": "Warp", "text": "NO_BIND"})
            self.assertEqual(s_unbound["data"]["deliveryState"], "rejected")
            self.assertEqual(post_count, 1)


if __name__ == "__main__":
    unittest.main()
