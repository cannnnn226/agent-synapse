"""从终端投递入口检查真实参数边界、写入字节和回车次数。仅替换终端与内核调用。"""
from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

from synapse import terminal_bg as terminal


class TestTerminalDelivery(unittest.TestCase):
    message = "test-only #R415"
    prompt = "history\n❯ "

    def setUp(self):
        self.argv = ["claude", "--resume", "one"]
        self.post_argv = self.argv
        self.pane = dict(
            window_id="12", tab_id="1", session_id="7", pane_id=7, title="work",
            tty_name="/dev/ttys007", is_at_shell_prompt=False, tail=self.prompt,
        )
        self.after = {"tail": self.prompt + self.message}
        self.script_result = "OK"
        self.write_rc = 0
        self.writes = []
        self.checks = []
        self.reads = 0
        for name, kwargs in (
            ("_find_wezterm_bin", {"return_value": "mock-wezterm"}),
            ("_run_cmd", {"side_effect": self.command}),
            ("_read_proc_argv_macos", {"side_effect": self.read_argv}),
        ):
            stub = patch.object(terminal, name, **kwargs)
            stub.start()
            self.addCleanup(stub.stop)

    def read_argv(self, pid):
        self.checks.append(pid)
        return self.post_argv if self.writes else self.argv

    def command(self, cmd, input_bytes=None, **kwargs):
        def result(body=b"", rc=0):
            return subprocess.CompletedProcess(cmd, rc, body if isinstance(body, bytes) else body.encode(), b"")

        pane = {**self.pane, **(self.after if self.writes else {})}
        if cmd[0] == "/bin/ps":
            # ps 始终丢失参数边界。旧版不请求 PID 时也返回它能识别的真实列序。
            pid = "701 " if "pid=" in cmd[-1] else ""
            flat = " ".join(self.argv or ["claude", "--resume", "one"])
            return result(f"{pid}S+ claude {flat}\n")
        if cmd[0] == "mock-wezterm":
            if "list" in cmd:
                return result(json.dumps([{k: v for k, v in pane.items() if k != "tail"}]))
            if "get-text" in cmd:
                self.reads += 1
                return result(pane["tail"])
            if "send-text" in cmd:
                self.writes.append(input_bytes)
                return result(rc=self.write_rc)
        if cmd[0] == "/usr/bin/osascript":
            script = cmd[cmd.index("-e") + 1]
            if script.strip().startswith("function run()"):
                self.reads += 1
                return result(json.dumps([pane]))
            sid, payload, target = cmd[-3:]
            self.assertEqual(sid, "7")
            self.writes.append(payload.encode() if payload else b"\r")
            if target.startswith("{"):
                expected = json.loads(target)
                self.assertEqual(expected["input"], pane["tail"].split("\n", 1)[1])
                self.assertIs(expected["enter"], not payload)
            return result(self.script_result, self.write_rc)
        self.fail(f"unexpected command: {cmd[0]}")

    def send(self, app="WezTerm", session="one", message=None):
        task = dict(callerAgent="claude", callerSession=session, callerPane="7")
        return terminal.background_send_terminal(app, task, message or self.message)

    def assert_unconfirmed(self, response):
        self.assertEqual(self.writes, [self.message.encode()])
        self.assertFalse(response["ok"])
        self.assertTrue(response["safetyBlock"])
        self.assertEqual(response["detail"], "submit_unconfirmed")
        self.assertIs(response.get("autoResendAllowed"), False)

    def test_note_must_not_redirect_a_real_session_flag(self):
        self.argv = self.post_argv = ["claude", "--note", "sample --resume two --thread", "--resume", "one"]
        rejected = self.send(session="two")
        self.assertEqual(self.writes, [])
        self.assertEqual(rejected["detail"], "session_mismatch")
        self.assertTrue(self.send()["ok"])
        self.assertEqual(self.writes, [self.message.encode(), b"\r"])
        self.assertEqual(self.checks, [701] * 4)

    def test_ps_alone_cannot_prove_ownership(self):
        self.argv = None
        response = self.send()
        self.assertEqual(self.writes, [])
        self.assertEqual(response["detail"], "session_binding_unverifiable")

    def test_malformed_or_quoted_flags_do_not_grant_ownership(self):
        for args in (["--resume one"], ["--note", "text --session one"],
                     ["--resume", "--", "--session", "one"], ["--resume", "one "],
                     ["--", "--resume", "one"], ["--thread=", "--resume=one"]):
            with self.subTest(args=args):
                self.argv = ["claude", *args]
                self.writes.clear()
                self.assertFalse(self.send()["ok"])
                self.assertEqual(self.writes, [])

    def test_partial_or_changed_echo_never_enters(self):
        for value in ("test-only", "#R415", "nope-only #R415", self.message + " ",
                      self.message + "\t", self.message + "\nother", "❯ " + self.message):
            with self.subTest(value=value):
                self.writes.clear()
                self.after = {"tail": self.prompt + value}
                self.assert_unconfirmed(self.send())
        for screen in ("", "changed\n❯ ", self.prompt.encode() + b"\xff" + self.message.encode()):
            with self.subTest(screen=screen):
                self.writes.clear()
                self.after = {"tail": screen}
                self.assert_unconfirmed(self.send())

    def test_full_echo_and_unchanged_no_echo_mux(self):
        body = "first\n\n 🚀\n❯ next"
        for screen in (self.prompt + body + "\n", self.prompt):
            with self.subTest(screen=screen):
                self.writes.clear()
                self.after = {"tail": screen}
                self.assertTrue(self.send(message=body)["ok"])
                self.assertEqual(self.writes, [body.encode(), b"\r"])

    def test_ambiguous_write_failure_blocks_resend(self):
        self.write_rc = 1
        self.assert_unconfirmed(self.send())

    def test_legacy_iterm_result_is_not_a_pre_write_rejection(self):
        for status in ("TITLE_CHANGED", "SHELL", "STALE"):
            with self.subTest(status=status):
                self.writes.clear()
                self.script_result = status
                self.assert_unconfirmed(self.send("iTerm2"))

    def test_iterm_rechecks_after_body_before_enter(self):
        for change in (dict(tail=None), dict(tail=self.prompt), dict(tail=self.prompt + "test-only"),
                       dict(tail=self.prompt + "intervening draft"), dict(is_at_shell_prompt=True),
                       dict(tty_name="/dev/ttys008"), dict(window_id="13"), dict(tab_id="2"), dict(title="other")):
            with self.subTest(change=change):
                self.writes.clear()
                self.reads = 0
                self.after = dict({"tail": self.prompt + self.message}, **change)
                self.assert_unconfirmed(self.send("iTerm2"))
                self.assertEqual(self.reads, 3)

    def test_wezterm_must_keep_the_same_target_after_payload(self):
        for change in (dict(tab_id="2"), dict(title="other"), dict(window_id="13")):
            with self.subTest(change=change):
                self.writes.clear()
                self.after = dict({"tail": self.prompt + self.message}, **change)
                self.assert_unconfirmed(self.send())

    def test_foreground_session_changed_after_payload(self):
        self.post_argv = ["claude", "--resume=two"]
        for app in ("WezTerm", "iTerm2"):
            with self.subTest(app=app):
                self.writes.clear()
                self.checks.clear()
                self.assert_unconfirmed(self.send(app))
                self.assertEqual(self.checks, [701] * 3)

    def test_iterm_exact_echo_enters_once(self):
        self.assertTrue(self.send("iTerm2")["ok"])
        self.assertEqual(self.writes, [self.message.encode(), b"\r"])
        self.assertEqual(self.checks, [701] * 3)
        self.assertEqual(self.reads, 3)
