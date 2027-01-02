"""会话 ID 只能绑定已核验的原进程。所有进程、终端和写入均为隔离夹具。"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from synapse import adapters, config, terminal_bg as bg, terminal_session as sessions


class SessionTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.home = Path(root.name).resolve()
        self.sid = str(uuid.uuid4())
        self.other = str(uuid.uuid4())
        env = patch.dict(os.environ, {
            "HOME": str(self.home), "SYNAPSE_HOME": str(self.home / "synapse"),
            "CODEX_HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.home),
            "SYNAPSE_DISABLE_LAUNCHCTL": "1", "SYNAPSE_RECEIPT_TIMEOUT": "0",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_codex_resume_is_an_interactive_subcommand_only(self):
        for argv in (["codex", "resume", self.sid],
                     ["codex", "--no-daemon", "-m", "model", "resume", "--no-alt-screen", self.sid]):
            self.assertEqual(bg._extract_session_ids_from_argv(argv), ([self.sid], False))
        for args in (["exec", "resume", self.sid], ["e", "resume", self.sid], ["--", "resume", self.sid],
                     ["--model", "resume", self.sid], ["--invalid", "resume", self.sid],
                     ["--thread", self.sid], ["queue", "--thread", self.sid],
                     ["resume", "--last", self.sid], ["fork", self.sid], ["resume", "--", self.sid]):
            with self.subTest(args=args):
                self.assertFalse(bg._extract_session_ids_from_argv(["codex", *args])[0])

    def test_claude_registration_precedes_startup_argv(self):
        root = self.home / "sessions"
        root.mkdir()
        pid = 341
        record = root / f"{pid}.json"
        record.write_text(json.dumps({"pid": pid, "kind": "interactive", "sessionId": self.sid}))
        row = dict(pid=pid, foreground=True, stat="S+", comm="claude.exe", argv=["claude.exe"])
        def verify():
            return bg.verify_pane_process_state(caller_agent="claude", caller_session=self.sid, tty_name="ttys009")[0]
        with patch.object(bg, "_list_tty_processes_detailed", return_value=[row]):
            self.assertTrue(verify())
            row["argv"].extend(["-r", self.other])
            self.assertFalse(verify())
            row["argv"] = ["claude.exe", "--resume", self.sid, "--fork-session"]
            self.assertFalse(verify())
            record.write_text("invalid")
            row["argv"] = ["claude.exe", "--resume", self.sid]
            self.assertFalse(verify())

    def test_noninteractive_claude_and_ambiguity_never_write(self):
        row = dict(pid=342, foreground=True, stat="S+", comm="claude")
        for argv in (["--resume", self.sid, "--fork-session"], ["--resume", self.sid, "-p", "hi"],
                     ["--print", "--session-id", self.sid], ["-r", self.sid, "--bg"],
                     ["--resume", self.sid, "--session-id", self.other], ["--thread", self.sid]):
            with self.subTest(argv=argv), patch.object(bg, "_list_tty_processes_detailed",
                                                        return_value=[dict(row, argv=["claude", *argv])]):
                self.assertFalse(bg.verify_pane_process_state(
                    caller_agent="claude", caller_session=self.sid, tty_name="ttys009")[0])

    def test_claude_guard_distinguishes_active_unknown_and_inactive(self):
        root = self.home / "sessions"
        root.mkdir()
        record = root / "341.json"
        record.write_text(json.dumps({"pid": 341, "kind": "interactive", "sessionId": self.sid}))
        rows = {341: sessions._Process(1, "S+", "ttys009", "now", "claude.exe")}
        with patch.object(sessions, "_processes", return_value=rows):
            self.assertEqual(sessions.claude_resume_guard(self.sid), "claude_session_active")
            self.assertEqual(sessions.claude_resume_guard(self.other), "")
            record.write_text("not json")
            self.assertEqual(sessions.claude_resume_guard(self.sid), "claude_session_activity_unknown")
            rows.clear()
            self.assertEqual(sessions.claude_resume_guard(self.sid), "")
        with patch.object(sessions, "_processes", side_effect=OSError):
            self.assertEqual(sessions.claude_resume_guard(self.sid), "claude_session_activity_unknown")

    def test_codex_lock_file_needs_one_matching_live_writer(self):
        lock = self.home / "thread-writer-locks" / (self.sid + ".lock")
        rollout = self.home / "sessions" / ("rollout-" + self.sid + ".jsonl")
        for path in (lock, rollout):
            path.parent.mkdir()
            path.touch()
        inspect = lambda: sessions.codex_writer(self.home, self.sid, str(rollout))
        owners = {lock: set(), rollout: set()}
        rows = {
            101: sessions._Process(100, "S+", "ttys002", "a", "codex"),
            100: sessions._Process(1, "S", "??", "b", "wezterm-gui"),
        }
        exe = {101: "/bin/codex", 100: "/Applications/WezTerm.app/Contents/MacOS/wezterm-gui"}
        with patch.object(sessions, "_file_writers", return_value=owners), \
                patch.object(sessions, "_processes", return_value=rows), \
                patch.object(sessions, "_executable", side_effect=exe.get), \
                patch.object(bg, "_read_proc_argv_macos", return_value=["codex"]) as read:
            self.assertEqual(inspect(), ("inactive", None))
            owners[lock] = {101}
            self.assertEqual(inspect(), ("unknown", None))
            owners[rollout] = {101, 102}
            self.assertEqual(inspect(), ("unknown", None))
            owners[rollout] = {101}
            self.assertEqual(inspect(), ("active", sessions.CodexWriter(101, "a", "ttys002", "wezterm")))
            exe[100] = "/tmp/WezTerm.app/Contents/MacOS/wezterm-gui"
            self.assertEqual(inspect()[1].driver, "")
            read.return_value = ["codex", "exec", "resume", self.sid]
            self.assertEqual(inspect(), ("active", None))

    def test_discovery_revalidates_id_pid_generation_and_draft(self):
        def proc(tty):
            target = tty == "ttys001"
            sid = self.sid if target or (self.duplicate and self.writes) else self.other
            start = "new" if self.changed and self.writes else "old"
            return [dict(pid=1 if target else 2, stat="S+", foreground=True, comm="claude",
                         started=start, argv=["claude", "-r", sid])]
        def run(cmd, input_bytes=None, **kw):
            if "list" in cmd:
                out = json.dumps([dict(pane_id=i, title=self.sid, tty_name=f"ttys00{i}") for i in (2, 1)])
            else:
                self.assertEqual(cmd[cmd.index("--pane-id")+1], "1")
                if "send-text" in cmd:
                    self.writes.append(input_bytes)
                out = "❯ " + ("draft" if self.draft else "")
            return subprocess.CompletedProcess(cmd, 0, out.encode(), b"")
        def send(**loc):
            return bg.background_send_terminal("WezTerm", dict(callerAgent="claude", callerSession=self.sid, **loc), "hi")
        with patch.object(bg, "_list_tty_processes_detailed", side_effect=proc), \
                patch.object(bg, "_find_wezterm_bin", return_value="/mock/wezterm"), \
                patch.object(bg, "_run_cmd", side_effect=run):
            self.duplicate = self.changed = self.draft = False
            self.writes = []
            self.assertEqual(send(callerPane="2")["detail"], "session_mismatch")
            self.assertEqual(send(callerPane="1", callerTab="7")["detail"], "stale_tab_id")
            self.assertEqual(send(callerWindow=self.sid)["detail"], "ambiguous_terminal_pane")
            self.draft = True
            self.assertEqual(send()["detail"], "terminal_draft_not_empty")
            self.assertEqual(self.writes, [])
            self.draft = False
            self.assertEqual(send()["matchReason"], "matched_session")
            self.assertEqual(self.writes, [b"hi", b"\r"])
            for self.duplicate, self.changed in ((True, False), (False, True)):
                self.writes = []
                result = send()
                self.assertEqual(result["detail"], "submit_unconfirmed")
                self.assertFalse(result["autoResendAllowed"])
                self.assertEqual(self.writes, [b"hi"])

    def test_only_one_unique_foreground_pane_is_eligible(self):
        loc = bg._extract_locators(dict(callerAgent="codex", callerSession=self.sid))
        panes = [dict(pane_id=i, tty_name=f"ttys00{i}") for i in (1, 2)]
        row = dict(pid=301, foreground=True, stat="S+", comm="codex", argv=["codex", "resume", self.sid])
        for rows, reason in (([row], "ambiguous_terminal_pane"),
                             ([dict(row, foreground=False)], "plain_shell_not_agent"),
                             ([dict(row, comm="zsh")], "plain_shell_not_agent"),
                             ([dict(row, argv=None)], "session_binding_unverifiable")):
            with patch.object(bg, "_list_tty_processes_detailed", return_value=rows):
                self.assertEqual(bg._select_unique_pane(panes, loc, id_key="pane_id"), (None, reason))


class AdapterTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.sid = str(uuid.uuid4())
        self.writer = sessions.CodexWriter(321, "a", "ttys011", "wave")
        self.cfg = config.default_config()
        self.cfg["_enforcePolicy"] = True
        self.cfg["agentTerminals"]["codex"] = "Wave"
        self.cfg["agentTerminals"]["claude"] = "Wave"
        self.cfg["agentWakeModes"]["claude"] = "cli"
        self.cfg["agentWakeModes"]["codex"] = "tui"
        def start(stub):
            self.addCleanup(stub.stop)
            return stub.start()
        start(patch.dict(os.environ, {"HOME": root.name, "SYNAPSE_HOME": root.name, "SYNAPSE_DISABLE_LAUNCHCTL": "1",
                                     "SYNAPSE_RECEIPT_TIMEOUT": "0"}, clear=True))
        start(patch.object(config, "load_config", return_value=self.cfg))
        start(patch.object(adapters.receipt_mod, "capture_session_baseline", return_value={
            "available": True, "baseline": {"rollout": "fake.jsonl"}}))
        start(patch.object(adapters, "send_macos_notification", return_value=True))
        start(patch.object(adapters, "find_wake_cli", return_value="/mock/cli"))
        self.lookup = start(patch.object(sessions, "codex_writer", return_value=("active", self.writer)))
        self.run = start(patch.object(adapters, "_run", return_value=subprocess.CompletedProcess(
            [], 0, f"Queued message {uuid.uuid4()} for thread {self.sid}.\n", "")))

    def send(self, agent="codex", **options):
        return adapters.wake_caller(dict(callerAgent=agent, callerSession=self.sid, **options), "hi")

    def test_active_cli_and_tui_do_not_start_or_resume(self):
        for mode in ("cli", "tui"):
            self.cfg["agentWakeModes"]["codex"] = mode
            self.run.reset_mock()
            result = self.send()
            self.run.assert_called_once_with(["/mock/cli", "queue", "--thread", self.sid, "--message", "hi"], timeout=30)
            self.assertEqual(result["resume"], "not_requested")
            self.assertFalse(result["terminalVisibilityVerified"])
            self.assertFalse(result["receiptVerified"])
            self.assertFalse(result["autoResendAllowed"])

    def test_explicit_pane_and_host_mismatch_never_use_queue(self):
        self.assertFalse(self.send(callerPane="3")["receiptVerified"])
        self.lookup.assert_not_called()
        self.cfg["agentTerminals"]["codex"] = "WezTerm"
        with patch.object(bg, "background_send_terminal") as fallback:
            self.assertEqual(self.send()["receiptDetail"], "codex_terminal_mismatch")
            self.lookup.return_value = ("active", None)
            self.assertEqual(self.send()["receiptDetail"], "codex_writer_unverified")
            fallback.assert_not_called()
        self.run.assert_not_called()

    def test_owner_changed_before_write_and_failed_receipt_do_not_resend(self):
        self.lookup.side_effect = [("active", self.writer), ("active", self.writer._replace(started="b"))]
        self.assertEqual(self.send()["receiptDetail"], "codex_writer_changed")
        self.run.assert_not_called()
        self.lookup.side_effect = None
        self.run.side_effect = subprocess.TimeoutExpired(["queue"], 30)
        result = self.send()
        self.assertEqual(result["deliveryState"], "submitted_unconfirmed")
        self.assertFalse(result["autoResendAllowed"])
        self.run.assert_called_once()

    def test_claude_active_unknown_or_opened_during_guard_never_resume(self):
        for checks in (["claude_session_active"], ["claude_session_activity_unknown"], ["", "claude_session_active"]):
            with patch.object(sessions, "claude_resume_guard", side_effect=checks):
                result = self.send("claude")
                self.assertFalse(result["receiptVerified"])
                self.assertFalse(result["autoResendAllowed"])
                self.assertEqual(result["receiptDetail"], checks[-1])
        self.run.assert_not_called()
