"""Gemini 续聊离线夹具，进程表、TTY、目录、存档、CLI 输出均为合成输入。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from synapse import gemini_resume as gemini


SID = "a1b2c3d4-e5f6-4890-abcd-ef1234567890"
OTHER = "a1b2c3d4-1111-4890-abcd-ef1234567890"
EXE = "/fixture/bin/gemini"


def _output(text):
    return subprocess.CompletedProcess([], 0, text.encode(), b"")


def _lines(*objects):
    return "".join(json.dumps(obj) + "\n" for obj in objects)


class TestPrepare(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.cwd = self.home / "project with spaces"
        self.cwd.mkdir()
        self.root = self.home / ".gemini"
        self.registry = self.root / "projects.json"
        self.folder = self.root / "tmp" / "project" / "chats"
        self.folder.mkdir(parents=True)
        self.registry.write_text(json.dumps({"projects": {str(self.cwd): "project"}}))
        self.marker = self.folder.parent / ".project_root"
        self.marker.write_text(str(self.cwd) + "\n")
        self.history = self.folder / "session-2026-12-29T12-00-a1b2c3d4.jsonl"
        self.meta = {"sessionId": SID, "projectHash": hashlib.sha256(str(self.cwd).encode()).hexdigest()}
        self.message = {"id": "1", "type": "user", "content": [{"text": "旧问题"}]}
        self.history.write_text(_lines(self.meta, self.message, {"$set": {"sessionId": SID}}))
        self.ps = mock.Mock(return_value=_output("1 ?? /sbin/launchd\n 2 ttys003 /bin/zsh\n"))
        self.argv = mock.Mock(return_value=["node", "/fixture/bundle/gemini.js"])
        for patch in (
            mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True),
            mock.patch.object(gemini.sys, "platform", "darwin"),
            mock.patch.object(gemini.terminal_bg, "_run_cmd", self.ps),
            mock.patch.object(gemini.terminal_bg, "_read_proc_argv_macos", self.argv),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def prepare(self, sid=SID, prompt="接着说", cwd=None):
        return gemini.prepare(EXE, sid, prompt, str(self.cwd) if cwd is None else cwd)

    def reject(self, error="gemini_history_unverified", **kwargs):
        with self.assertRaises(ValueError) as raised:
            self.prepare(**kwargs)
        self.assertEqual(raised.exception.args, (error,))

    def test_offline_uses_exact_uuid_and_single_opaque_prompt_argument(self):
        old_contents = self.history.read_bytes()
        prompt = '--resume=latest\n--worktree=/xx --session-id="other"\n多行=二'
        self.assertEqual(self.prepare(prompt=prompt),
                         [EXE, "--resume", SID, "--output-format", "json", "--prompt=" + prompt])
        self.assertEqual(self.history.read_bytes(), old_contents)
        self.ps.assert_called_once()
        self.argv.assert_not_called()

    def test_rejects_implicit_or_partial_id_before_any_probe(self):
        for sid in (None, "", "latest", "1", " " + SID, SID.upper(), SID[:8], SID.replace("-", ""),
                    "--resume", "../" + SID, "00000000-0000-0000-0000-000000000000"):
            with self.subTest(sid=sid):
                self.reject("gemini_invalid_session_id", sid=sid)
        self.ps.assert_not_called()

    def test_rejects_commands_and_non_text_before_any_probe(self):
        for prompt in (None, " \n", "/clear", "  /resume", "读 @secret.txt", "非法\x00", "\udfff"):
            with self.subTest(prompt=repr(prompt)):
                self.reject("gemini_invalid_prompt", prompt=prompt)
        self.ps.assert_not_called()

    def test_original_project_is_mandatory(self):
        for cwd in ("", ".", str(self.home / "missing"), str(self.history)):
            self.reject("gemini_invalid_cwd", cwd=cwd)
        self.reject(cwd=str(self.home))
        self.registry.unlink()
        self.reject()
        self.assertFalse(self.registry.exists())

    def test_project_owner_must_be_unambiguous(self):
        self.marker.write_text(str(self.home))
        self.reject()
        self.marker.unlink()
        for projects in ({str(self.cwd): "project", str(self.home): "project"},
                         {str(self.cwd): "../project"}, {str(self.cwd): "project", "other": []}):
            self.registry.write_text(json.dumps({"projects": projects}))
            self.reject()

    def test_custom_home_and_sandbox_match_cli_storage_layout(self):
        alternate = self.home / "isolated" / ".cache"
        alternate.mkdir(parents=True)
        self.root.rename(alternate / ".gemini")
        self.reject()
        os.environ.update(GEMINI_CLI_HOME=str(alternate.parent), SANDBOX="sandbox-exec")
        self.assertEqual(self.prepare()[2], SID)

    def test_same_prefix_does_not_identify_history_and_duplicate_full_id_is_ambiguous(self):
        other = self.folder / "session-unknown-name.jsonl"
        self.reject(sid=OTHER)
        other.write_text(_lines(dict(self.meta, sessionId=OTHER), self.message))
        self.assertEqual(self.prepare()[2], SID)
        self.assertEqual(self.prepare(sid=OTHER)[2], OTHER)
        other.write_text(self.history.read_text())
        self.reject()

    def test_inconsistent_metadata_missing_or_malformed_history(self):
        for contents in ("", "{bad", _lines(self.meta), _lines(dict(self.meta, kind="subagent"), self.message),
                         _lines(dict(self.meta, projectHash="foreign"), self.message),
                         _lines(self.meta, self.message, {"$set": {"sessionId": OTHER}}),
                         _lines(self.meta, self.message, {"$set": {"messages": []}}),
                         _lines(self.meta, self.message, {"$set": {"projectHash": "foreign"}})):
            with self.subTest(length=len(contents)):
                self.history.write_text(contents)
                self.reject()
        self.history.unlink()
        self.reject()

    def test_symlink_cannot_supply_a_history(self):
        external = self.home / "external.jsonl"
        self.history.rename(external)
        self.history.symlink_to(external)
        self.reject()

    def test_legacy_json_must_have_no_existing_append_destination(self):
        self.history.unlink()
        legacy = self.history.with_suffix(".json")
        legacy.write_text(json.dumps(dict(self.meta, messages=[self.message]), indent=2))
        self.assertEqual(self.prepare()[2], SID)
        self.history.write_text(_lines(dict(self.meta, sessionId=OTHER), self.message))
        self.reject()

    def interactive(self, project):
        self.ps.side_effect = [_output("42 ttys007 /usr/local/bin/node\n"),
                               _output(f"p42\0\nfcwd\0n{project}\0\n")]

    def test_open_tui_is_never_resumed_by_separate_process_even_after_switch(self):
        for flags in ([], ["--resume", SID], ["--resume=" + OTHER]):
            with self.subTest(flags=flags):
                self.interactive(self.cwd)
                self.argv.return_value = ["node", "--max-old-space-size=1000", EXE, *flags]
                self.reject("gemini_terminal_required")

    def test_current_session_environment_also_requires_original_terminal(self):
        os.environ["GEMINI_SESSION_ID"] = SID
        self.reject("gemini_terminal_required")
        self.ps.assert_not_called()

    def test_other_project_and_unrelated_node_process_are_not_target_tui(self):
        self.interactive(self.home)
        self.assertEqual(self.prepare()[2], SID)
        self.interactive(self.cwd)
        self.argv.return_value = ["node", "/fixture/other.js", EXE, "--resume", SID]
        self.assertEqual(self.prepare()[2], SID)

    def test_unverifiable_terminal_never_starts_cli(self):
        for side_effect in ([_output("")], [_output("bad data")], [subprocess.TimeoutExpired("ps", 4)],
                            [_output("42 ttys007 node\n"), _output("p42\0\n")],
                            [_output("42 ttys007 node\n"), _output("p43\0\nfcwd\0n/\0\n")],
                            [subprocess.CompletedProcess([], 1, b"", b"private")]):
            self.ps.side_effect = side_effect
            self.reject("gemini_terminal_unverified")
        self.interactive(self.cwd)
        self.argv.return_value = None
        self.reject("gemini_terminal_unverified")


class TestParse(unittest.TestCase):
    def test_single_final_response_bound_to_exact_uuid(self):
        result = {"session_id": SID, "response": "  回答\n第二行  ", "stats": {}, "warnings": []}
        self.assertEqual(gemini.parse(json.dumps(result, indent=2), SID), "回答\n第二行")

    def test_any_warning_error_or_invalid_frame_is_a_sanitized_failure(self):
        obj = {"session_id": SID, "response": "private"}
        text = json.dumps(obj)
        failures = [None, "", "private", text + text, "log\n" + text, text[:-1], json.dumps([obj]),
                    text[:-1] + ', "session_id": "' + SID + '"}', text[:-1] + ', "stats": {"v":NaN}}',
                    _lines({"type": "init", "session_id": SID}, {"type": "result", "status": "success"})]
        for change in ({"error": {"type": "INVALID_STREAM"}}, {"error": None}, {"warnings": ["stopped"]},
                       {"session_id": OTHER}, {"session_id": None}, {"sessionId": OTHER}, {"stats": "invalid"},
                       {"response": []}, {"response": "\x00"}, {"response": "  "}, {"response": "\udfff"}):
            failures.append(json.dumps({**obj, **change}))
        for stdout in failures:
            with self.subTest(stdout=stdout), self.assertRaises(ValueError) as raised:
                gemini.parse(stdout, SID)
            self.assertEqual(raised.exception.args, ("gemini_invalid_response",))
