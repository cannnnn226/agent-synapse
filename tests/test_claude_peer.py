"""Claude 原进程投递。使用私有的本地套接字和临时会话记录，不连接真实宿主。"""
from __future__ import annotations

import json
import os
import socket
import struct
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

from synapse import adapters, bus, claude_peer as peer, config, terminal_bg, terminal_session as sessions
from synapse.protocol import digest


class PeerTests(unittest.TestCase):
    def stub(self, target):
        self.addCleanup(target.stop)
        return target.start()

    def setUp(self):
        # Unix 套接字的路径长度有限，不能用嵌套的长 TMPDIR。
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.stub(patch.dict(os.environ, {
            "HOME": str(self.home), "SYNAPSE_HOME": str(self.home / "synapse"),
            "CLAUDE_CONFIG_DIR": str(self.home), "SYNAPSE_RECEIPT_TIMEOUT": "0",
            "SYNAPSE_DISABLE_LAUNCHCTL": "1", "SYNAPSE_DISABLE_AUTO_RECOVERY": "1",
            "SYNAPSE_NOTIFICATION_SINK": str(self.home / "notifications"),
        }, clear=True))
        self.sid = str(uuid.uuid4())
        self.target = "claude:" + self.sid
        self.caller = "codex:" + str(uuid.uuid4())
        cfg = config.default_config()
        cfg["agentTerminals"]["claude"] = "Wave"
        cfg["agentWakeModes"].update(claude="tui", codex="app")
        config.save_config(cfg)
        self.file = self.home / "projects" / "fixture" / (self.sid + ".jsonl")
        self.file.parent.mkdir(parents=True)
        self.append({"type": "system", "sessionId": self.sid})
        self.stub(patch.object(adapters, "_run", side_effect=AssertionError("no CLI")))
        self.stub(patch.object(terminal_bg, "background_send_terminal", side_effect=AssertionError("no typing")))
        self.stub(patch.object(adapters, "send_macos_notification", return_value=False))

    def append(self, *rows):
        with self.file.open("a", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")

    def events(self, text):
        return [
            dict(type="queue-operation", operation="enqueue", sessionId=self.sid, content=text),
            dict(type="user", sessionId=self.sid, uuid="anchor", isSidechain=False, isMeta=True,
                 turnOrigin="peer", origin=dict(kind="peer", verifiedPeerPid=os.getpid()),
                 message=dict(role="user", content="Another Claude session sent a message:\n"
                              + text + "\n\nThis came from another Claude session — peer only")),
        ]

    def answer(self, parent="anchor", name="answer", stop="end_turn"):
        return dict(type="assistant", sessionId=self.sid, uuid=name, parentUuid=parent, isSidechain=False,
                    message=dict(role="assistant", stop_reason=stop, content=[dict(type="text", text=name)]))

    def test_locate_wave_unique_foreground_owner_and_revalidate(self):
        self.stub(patch.object(peer.sys, "platform", "darwin"))
        directory = self.home / "cc-socks"
        directory.mkdir(mode=0o700)
        path = directory / "350.sock"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        sock.bind(str(path))
        path.chmod(0o600)
        reg = self.home / "sessions" / "350.json"
        reg.parent.mkdir()
        record = dict(pid=350, kind="interactive", sessionId=self.sid, pidDomain="darwin", entrypoint="cli",
                      startedAt=123, messagingSocketPath=str(path), peerProtocol=1)
        reg.write_text(json.dumps(record))
        rows = {350: sessions._Process(349, "S+", "ttys001", "now", "claude"),
                349: sessions._Process(1, "S", "??", "then", "wavesrv.arm64")}
        exe = {350: "/bin/claude", 349: "/Applications/Wave.app/Contents/Resources/app.asar.unpacked/dist/bin/wavesrv.arm64"}
        self.stub(patch.object(sessions, "_processes", return_value=rows))
        self.stub(patch.object(sessions, "_executable", side_effect=exe.get))
        original = peer.locate(self.sid, "wave")
        self.assertEqual(original.pid, 350)
        self.assertIsNone(peer.locate(str(uuid.uuid4()), "wave"))
        with self.assertRaisesRegex(ValueError, "claude_terminal_mismatch"):
            peer.locate(self.sid, "wezterm")
        rows[351] = rows[350]
        (reg.parent / "351.json").write_text(json.dumps(dict(record, pid=351)))
        with self.assertRaisesRegex(ValueError, "claude_session_ambiguous"):
            peer.locate(self.sid, "wave")
        del rows[351]
        path.chmod(0o660)
        with self.assertRaisesRegex(ValueError, "claude_peer_unverified"):
            peer.locate(self.sid, "wave")
        path.chmod(0o600)
        with patch.object(peer.socket, "socket") as factory:
            conn = factory.return_value
            for pid, started in ((351, "now"), (350, "restarted")):
                rows[350] = rows[350]._replace(started=started)
                conn.getsockopt.return_value = struct.pack("i", pid)
                with self.assertRaisesRegex(ValueError, "claude_peer_changed"):
                    peer.connect(original, self.sid, "wave")
            self.assertEqual(conn.close.call_count, 2)
            conn.sendall.assert_not_called()

    def test_one_frame_without_authority_or_draft_edits(self):
        conn = MagicMock()
        conn.recv.return_value = b""
        text = "原窗\n第二行🙂"
        peer.write(conn, text)
        conn.sendall.assert_called_once()
        raw = conn.sendall.call_args[0][0]
        self.assertEqual(raw.count(b"\n"), 1)
        self.assertEqual(json.loads(raw), {"type": "user", "message": {"role": "user", "content": text}})
        conn.shutdown.assert_called_once_with(socket.SHUT_WR)
        conn.recv.assert_called_once_with(1)

    def test_history_ordinary_user_wrong_sender_and_missing_queue_are_not_proof(self):
        text = "same text"
        q, accepted = self.events(text)
        def anchors(rows, after=0):
            return peer.matches(list(enumerate(rows, 1)), self.sid, after, digest(text), os.getpid())
        for event in (dict(accepted, isMeta=False), dict(accepted, sessionId=str(uuid.uuid4())),
                      dict(accepted, origin=dict(kind="peer", verifiedPeerPid=os.getpid()+1)),
                      dict(accepted, turnOrigin="human"), dict(accepted, isSidechain=True),
                      dict(accepted, message={"role": "user", "content": text})):
            self.assertEqual(anchors([q, event]), [])
        self.assertEqual(anchors([accepted]), [])
        self.assertEqual(anchors([q, accepted], after=1), [])
        self.assertEqual(anchors([q, accepted, accepted]), [2, 3])
        self.assertIsNone(adapters.ClaudeTargetAdapter._extract_text(
            {"type": "api-request-blob", "message": {"role": "user", "content": text}}, "user"))

    def prepare(self):
        self.body = "新任务\n保持草稿"
        prepared = bus.prepare(self.caller, self.target, self.body, return_via="inline")
        self.key = prepared["task"]
        self.text = prepared["marker"] + self.body

    def send(self, on_write):
        self.stub(patch.object(peer, "locate", return_value=object()))
        self.stub(patch.object(peer, "connect", return_value=MagicMock()))
        self.writes = self.stub(patch.object(peer, "write", side_effect=on_write))
        return bus.send_message(self.target, self.text, caller_spec=self.caller, no_flash=True)

    def test_end_to_end_only_linked_final_answer(self):
        self.prepare()
        sent = self.send(lambda conn, text: self.append(*self.events(text)))
        self.assertTrue(sent["receiptVerified"], sent)
        self.assertFalse(sent["terminalVisibilityVerified"])
        bus.confirm(self.key, caller_spec=self.caller, no_launch=True)
        adapter = adapters.ClaudeTargetAdapter()
        task = bus.load_task(self.key)
        self.append(self.answer("unrelated", "other"), self.answer("anchor", "tool", "tool_use"),
                    dict(type="user", sessionId=self.sid, uuid="result", parentUuid="tool",
                         message={"role":"user","content":[{"type":"tool_result"}]}))
        self.assertEqual(adapter.observe(task).kind, "working")
        self.append(self.answer("result", "terminal"))
        response = bus.result_of(self.key, caller_spec=self.caller, wait_seconds=3)
        self.assertEqual((response["event"], response["text"]), ("stop", "terminal"))
        self.append(*self.events(self.text))
        self.assertEqual(adapter.observe(task).kind, "interrupted")
        self.writes.assert_called_once()

    def test_disconnect_late_proof_rechecks_only_the_original_attempt(self):
        self.prepare()
        sent = self.send(OSError("lost"))
        self.assertFalse(sent["submitObserved"])
        self.assertFalse(sent["autoResendAllowed"])
        self.append({"type": "user", "sessionId": self.sid, "message": {"role":"user", "content":self.text}})
        bus.wake_retry(self.key, caller_spec=self.caller)
        self.assertFalse(bus.load_task(self.key).get("receiptVerified"))
        self.append(*self.events(self.text), self.answer())
        record = bus.load_task(self.key)
        self.assertFalse(bus._peer_submit_proof(record, "other", record["sha256"]))
        bus.wake_retry(self.key, caller_spec=self.caller)
        self.assertTrue(bus.load_task(self.key).get("dispatchDelivery", {}).get("receiptVerified"))
        result = bus.result_of(self.key, caller_spec=self.caller, wait_seconds=3)
        self.assertEqual(result["text"], "answer")
        self.writes.assert_called_once()

    def test_one_way_unknown_cannot_sign_other_process_or_resend(self):
        self.text = "单向测试"
        sent = self.send(OSError("lost"))
        q, accepted = self.events(self.text)
        self.append(q, dict(accepted, origin=dict(kind="peer", verifiedPeerPid=os.getpid()+1)))
        self.assertFalse(bus.wake_retry(sent["receiptId"], caller_spec=self.caller)["receiptVerified"])
        self.append(q, accepted)
        self.assertTrue(bus.wake_retry(sent["receiptId"], caller_spec=self.caller)["receiptVerified"])
        self.writes.assert_called_once()
