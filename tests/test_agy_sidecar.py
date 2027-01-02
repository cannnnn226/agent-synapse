"""用隔离 HOME、独立 Python 进程和假 agentapi 核验宿主通道，不接触真实 App。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from synapse import adapters, agy_sidecar_config as registration, bus, receipt
from synapse import agy_sidecar as channel
from synapse.protocol import digest
from tests.test_r15_wrong_session_wait import _IsolatedDesktopHost, _append_agy_user


_AGENTAPI = r"""
import hashlib, json, sys, time
from pathlib import Path
home = Path.home()
mode = (home / "mode").read_text()
command = sys.argv[1]
sid = (home / "target").read_text()
with (home / "calls").open("a") as log:
    log.write(command + "\n")
if command == "get-conversation-metadata":
    assert sys.argv[2:] == [sid]
    metadata = {"createdAt": 1, "rootConversationId": sid}
    if mode == "wrong_root":
        metadata["rootConversationId"] = "other"
    if mode == "other_id":
        metadata["conversationId"] = "other"
    if mode == "child":
        metadata["parentConversationId"] = "parent"
    if mode == "bad_metadata":
        metadata.pop("createdAt")
    if mode == "slow_metadata":
        time.sleep(2)
    print(json.dumps({"response": {"conversationMetadata": {"metadata": metadata}}}))
elif command == "send-message":
    assert len(sys.argv) == 5 and sys.argv[2:4] == ["--as-user", sid]
    with (home / "sends").open("a") as log:
        log.write(hashlib.sha256(sys.argv[4].encode()).hexdigest() + "\n")
    if mode == "append":
        transcript = home / ".gemini/antigravity/brain" / sid / ".system_generated/logs/transcript_full.jsonl"
        step = json.loads(transcript.read_text().splitlines()[-1])["step_index"] + 1
        row = dict(step_index=step, type="USER_INPUT", source="USER_EXPLICIT", status="DONE",
                   content="<USER_REQUEST>\n" + sys.argv[4] + "\n</USER_REQUEST>")
        with transcript.open("a") as log:
            log.write(json.dumps(row) + "\n")
    if mode == "drop":
        sys.exit(1)
    if mode == "slow":
        time.sleep(2)
    if mode == "error":
        print(json.dumps({"response": {"sendMessage": {"error": sys.argv[4]}}}))
    elif mode == "negative":
        print(json.dumps({"response": {"sendMessage": {"ok": False}}}))
    elif mode == "bad_receipt":
        print(json.dumps({"response": {}}))
    else:
        print(json.dumps({"response": {"sendMessage": {}}}))
else:
    sys.exit(2)
"""


class SidecarTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.host = _IsolatedDesktopHost(Path(tmp.name))
        self.home = self.host.home
        self.sid = self.host.agy_target
        self.body = "[synapse:fixture]\n" + "x\n\t🌱" * 340
        (self.home / "target").write_text(self.sid)
        self.mode = self.home / "mode"
        self.mode.write_text("normal")
        self.executable = self.home / "agentapi"
        self.executable.write_text("#!" + sys.executable + "\n" + _AGENTAPI)
        self.executable.chmod(0o700)
        env = {k: self.host.env[k] for k in ("HOME", "SYNAPSE_HOME", "SYNAPSE_DISABLE_LAUNCHCTL", "PYTHONPATH",
                                             "SYNAPSE_GUI_BIN", "SYNAPSE_NOTIFICATION_SINK", "SYNAPSE_RECEIPT_TIMEOUT")}
        env.update(PATH=str(self.home), ANTIGRAVITY_EXECUTABLE_DATA_DIR=str(self.home))
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.name = registration.register(self.sid)["sidecarId"]
        self.host_config = self.home / ".gemini/config/config.json"
        self.host_config.write_text(json.dumps({"sidecars": {self.name: {"enabled": True}}}))
        os.environ["SYNAPSE_AGY_SIDECAR_ID"] = self.name
        self.proc = None
        self.addCleanup(self.stop)

    def start(self, *, all_sessions=False):
        if all_sessions:
            self.assertFalse(registration.unregister(expected_id=self.name)["selected"])
            self.name = registration.enable_all()["sidecarId"]
            # 普通客户端不继承宿主环境。只有宿主进程携带自己的登记 ID。
            os.environ.pop("SYNAPSE_AGY_SIDECAR_ID", None)
        env = dict(os.environ, SYNAPSE_AGY_SIDECAR_ID=self.name)
        self.proc = subprocess.Popen([sys.executable, "-B", "-m", "synapse.agy_sidecar"], env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        limit = time.monotonic() + 5
        while time.monotonic() < limit and self.proc.poll() is None:
            if channel.status()["ready"]:
                return
            time.sleep(0.02)
        self.fail("sidecar did not become ready")

    def stop(self):
        if self.proc:
            if self.proc.poll() is None:
                self.proc.kill()
            out, err = self.proc.communicate(timeout=5)
            self.proc = None
            self.assertEqual((out, err), (b"", b""))

    @staticmethod
    def request_id(request):
        return "message:send-" + digest(request)[:12] if request else ""

    def send(self, request="fixture", gate=lambda: None, timeout=5, text=None, session=None, **overrides):
        key = self.request_id(request)
        body = self.body if text is None else text
        sid = self.sid if session is None else session
        def authorize():
            result = gate()
            if result is not None:
                return result
            task = key.partition(":")[2]
            folder = self.host.syn_home / "dispatches" / task
            folder.mkdir(parents=True, mode=0o700, exist_ok=True)
            path = folder / "task.json"
            attempt = dict(wakeChannel="antigravity_sidecar", targetAgent="agy", targetSession=sid,
                           expectedSha256=digest(body), startedAt=time.time(), sidecarRequest=key,
                           stage="write_in_flight", sidecarId=self.name,
                           receiptBaseline=receipt.capture_session_baseline("agy", sid, adapters))
            attempt.update(overrides)
            path.write_text(json.dumps(dict(task=task, inFlightAttempt=attempt)))
            path.chmod(0o600)
        res = channel.send(sid, body,
                           request_id=key, before_send=authorize, deadline=time.monotonic() + timeout)
        self.assertIs(type(res["ok"]), bool)
        self.assertIs(type(res["attempted"]), bool)
        self.assertIs(type(res["reason"]), str)
        self.assertNotIn(self.body, str(res))
        return res

    def lines(self, name="sends"):
        path = self.home / name
        return path.read_text().splitlines() if path.exists() else []

    def test_channel_probe_needs_no_session_and_target_probe_checks_root(self):
        offline = self.home / "offline"
        self.host.agy_brain.rename(offline)
        self.start(all_sessions=True)
        self.assertTrue(channel.status()["ready"])
        self.assertFalse(channel.status(self.sid)["ready"])
        self.assertEqual(self.lines("calls"), [])
        offline.rename(self.host.agy_brain)
        self.assertTrue(channel.status(self.sid)["ready"])
        for mode in ("child", "wrong_root", "other_id", "bad_metadata"):
            self.mode.write_text(mode)
            self.assertFalse(channel.status(self.sid)["ready"])
            self.assertFalse(self.send()["attempted"])
        self.assertTrue(channel.status()["ready"])
        self.assertEqual(self.lines("calls"), ["get-conversation-metadata"] * 9)
        self.assertFalse(self.lines())

    def test_one_host_delivers_each_bus_request_only_to_its_named_root(self):
        self.start(all_sessions=True)
        self.mode.write_text("append")
        initial = self.host.read_state()
        targets = [(self.sid, self.host.agy_transcript, 11),
                   (self.host.agy_other, self.host.agy_other_transcript, 6)]
        for sid, transcript, anchor in targets:
            (self.home / "target").write_text(sid)
            other = next(path for name, path, _ in targets if name != sid)
            previous = other.read_bytes()
            result = bus.send_message("agy:" + sid, sid, caller_spec="codex:" + self.host.codex_caller,
                                      mode="app", no_flash=True, strict_atomic=True)
            self.assertEqual(result["wakeChannel"], adapters.AGY_SIDECAR)
            self.assertTrue(result["receiptVerified"], result)
            self.assertEqual(result["receiptAnchor"], anchor)
            self.assertEqual(len(transcript.read_text().splitlines()), 2)
            self.assertEqual(other.read_bytes(), previous)
        self.assertEqual(self.lines(), [digest(sid) for sid, _, _ in targets])
        self.assertEqual(self.lines("calls"), ["get-conversation-metadata", "send-message"] * 2)
        self.mode.write_text("child")
        rejected = bus.send_message("agy:" + self.host.agy_other, "blocked", mode="app")
        self.assertEqual(rejected["receiptDetail"], "sidecar_preflight_failed")
        self.assertFalse(rejected["autoResendAllowed"])
        self.assertEqual(self.host.read_state(), initial)
        self.assertFalse(self.host.events_file.exists())

    def test_all_sessions_rejects_ambiguous_or_missing_targets_on_both_sides(self):
        self.start(all_sessions=True)
        gate = mock.Mock(return_value=None)
        _, path = channel._paths()
        for sid in ("", "*", self.sid[:8], self.sid.upper(), self.sid + "," + self.host.agy_other,
                    "00000000-0000-0000-0000-000000000000", self.host.codex_caller, [self.sid]):
            self.assertFalse(self.send(session=sid, gate=gate)["attempted"])
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(str(path))
                header = {"session": sid, "id": digest("request"), "sha": digest(self.body),
                          "expires": time.time() + 3, "sidecarId": self.name}
                channel._write(conn, header, time.monotonic() + 3)
                self.assertEqual(conn.recv(1), b"")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.connect(str(path))
            header = {"session": "", "id": "", "sha": "", "expires": time.time() + 3, "sidecarId": "other"}
            channel._write(conn, header, time.monotonic() + 3)
            self.assertEqual(conn.recv(1), b"")
        gate.assert_not_called()
        self.assertFalse(self.lines("calls"))
        self.assertTrue(channel.status()["ready"])

    def test_all_sessions_requires_matching_pending_attempt_and_blocks_cross_target_replay(self):
        self.start(all_sessions=True)
        stale = receipt.capture_session_baseline("agy", self.sid, adapters)
        _append_agy_user(self.host.agy_transcript, 11, "interruption")
        self.assertFalse(self.send("stale", receiptBaseline=stale)["ok"])
        for key, value in (("targetSession", self.host.agy_other), ("sidecarId", "previous"),
                           ("receiptBaseline", receipt.capture_session_baseline("agy", self.host.agy_other, adapters))):
            result = self.send(key, **{key: value})
            self.assertTrue(result["attempted"])
            self.assertFalse(result["ok"])
        self.assertFalse(self.lines())
        self.assertTrue(self.send()["ok"])
        gate = mock.Mock(return_value=None)
        self.assertEqual(self.send(session=self.host.agy_other, gate=gate)["reason"], "duplicate")
        gate.assert_not_called()
        self.assertEqual(self.lines(), [digest(self.body)])

    def test_all_sessions_cannot_transfer_pending_request_to_fresh_registration(self):
        self.start(all_sessions=True)
        def change():
            registration.unregister(expected_id=self.name)
            registration.enable_all()
        result = self.send(gate=change)
        self.assertFalse(result["attempted"])
        self.assertEqual(result["reason"], "expired_or_disabled")
        self.assertEqual(registration.active_session(), "*")
        self.assertNotEqual(registration.status()["sidecarId"], self.name)
        self.assertEqual(self.proc.wait(timeout=3), 0)
        self.assertFalse(channel.status()["ready"])
        self.assertFalse(self.lines())

    def test_disabled_wrong_host_and_missing_listener_have_no_effects(self):
        gate = mock.Mock(return_value=None)
        for sid in ("", "invalid", self.sid):
            with mock.patch.object(registration, "active_session", return_value=sid):
                self.assertIs(channel.status()["ready"], False)
                self.assertFalse(self.send(gate=gate)["attempted"])
                with mock.patch.dict(os.environ, {"ANTIGRAVITY_EXECUTABLE_DATA_DIR": ""}):
                    self.assertNotEqual(channel.serve(), 0)
        for missing in ({"PATH": str(self.host.syn_home)}, {"SYNAPSE_HOME": ""}, {"SYNAPSE_AGY_SIDECAR_ID": ""},
                        {"SYNAPSE_AGY_SESSION_ID": self.host.agy_other}):
            with mock.patch.dict(os.environ, missing):
                self.assertNotEqual(channel.serve(), 0)
        gate.assert_not_called()
        self.assertFalse((self.host.syn_home / "agy-sidecar").exists())
        self.assertEqual(self.lines("calls"), [])

    def test_private_channel_and_single_dispatch_after_preflight(self):
        with mock.patch.dict(os.environ, {"SYNAPSE_AGY_SESSION_ID": self.sid}):
            self.start()
        state, sock = channel._paths()
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(sock.stat().st_mode), 0o600)
        self.assertNotEqual(channel.serve(), 0)
        seen = []
        def gate():
            seen.append((len(self.lines("calls")), self.lines()))
        self.assertTrue(self.send(gate=gate)["ok"])
        self.assertEqual(seen, [(2, [])])
        self.assertEqual(self.lines("calls"), ["get-conversation-metadata"] * 2 + ["send-message"])
        self.assertEqual(self.lines(), [digest(self.body)])
        claim = state / digest(self.request_id("fixture"))
        self.assertRegex(claim.read_text(), "^[a-f0-9]{64}$")
        self.assertEqual(stat.S_IMODE(claim.stat().st_mode), 0o600)
        self.assertEqual(set(state.iterdir()), {sock, claim})

    def test_wrong_session_invalid_request_and_untrusted_metadata_do_not_call_gate(self):
        self.start()
        gate = mock.Mock(return_value=None)
        for args in (dict(session=self.host.agy_other), dict(session=""), dict(request=""),
                     dict(timeout=-1), dict(timeout=float("nan")), dict(text="\0"),
                     dict(text="--model=override"), dict(text="x" * (channel._MAX_BYTES + 1))):
            self.assertFalse(self.send(gate=gate, **args)["attempted"])
        self.assertEqual(self.lines("calls"), ["get-conversation-metadata"])
        for mode in ("wrong_root", "other_id", "bad_metadata", "slow_metadata"):
            self.mode.write_text(mode)
            self.assertFalse(self.send(gate=gate, timeout=0.3 if mode == "slow_metadata" else 4)["attempted"])
        gate.assert_not_called()
        self.assertEqual(self.lines(), [])

    def test_rejected_raised_expired_and_revoked_gate_never_sends(self):
        self.start()
        for gate in (mock.Mock(return_value=False), mock.Mock(return_value={}),
                     mock.Mock(side_effect=RuntimeError(self.body))):
            self.assertFalse(self.send(gate=gate)["attempted"])
            gate.assert_called_once_with()
        self.assertFalse(self.send(gate=lambda: time.sleep(0.4), timeout=0.35)["attempted"])
        def disable():
            self.host_config.write_text("{}")
        self.assertFalse(self.send(gate=disable)["attempted"])
        self.assertEqual(self.proc.wait(timeout=3), 0)
        self.assertFalse(channel.status()["ready"])
        self.assertEqual(self.lines(), [])

    def test_duplicate_same_id_even_changed_body_and_host_restart(self):
        self.start()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.send, ["fixture", "fixture"]))
        self.assertEqual(sorted(r["reason"] for r in results), ["accepted", "duplicate"])
        self.stop()
        self.start()
        gate = mock.Mock(return_value=None)
        self.assertEqual(self.send(gate=gate, text="other")["reason"], "duplicate")
        gate.assert_not_called()
        self.assertEqual(self.lines(), [digest(self.body)])

    def test_dropped_invalid_and_late_ack_cannot_trigger_replay(self):
        self.start()
        modes = ("drop", "bad_receipt", "error", "negative", "slow")
        for mode in modes:
            self.mode.write_text(mode)
            result = self.send(mode, timeout=0.6 if mode == "slow" else 5)
            self.assertFalse(result["ok"])
            self.assertTrue(result["attempted"])
            self.assertEqual(self.send(mode)["reason"], "duplicate")
        self.stop()
        self.mode.write_text("normal")
        self.start()
        self.assertEqual(self.send("slow")["reason"], "duplicate")
        self.assertEqual(self.lines(), [digest(self.body)] * len(modes))

    def test_client_rejects_unbound_preflight_or_ack(self):
        self.start()
        read = channel._read
        for stage in ("ready", "accepted"):
            def tamper(*args):
                response = read(*args)
                if response.get("state") == stage:
                    response["binding"] = digest("other")
                return response
            gate = mock.Mock(return_value=None)
            with mock.patch.object(channel, "_read", side_effect=tamper):
                result = self.send(stage, gate=gate)
            self.assertFalse(result["ok"])
            self.assertEqual(result["attempted"], stage == "accepted")
            self.assertEqual(gate.called, stage == "accepted")
        self.assertEqual(self.lines(), [digest(self.body)])

    def test_wrong_digest_stale_nonce_and_revoked_session_block_server_commit(self):
        self.start()
        _, path = channel._paths()
        for fault in ("text", "nonce", "binding", "revoked"):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(str(path))
                limit = time.monotonic() + 4
                header = {"session": self.sid, "id": digest(fault), "sha": digest(self.body),
                          "expires": time.time() + 4}
                channel._write(conn, header, limit)
                ready = channel._read(conn, limit)
                self.assertEqual(ready["state"], "ready")
                data = {"nonce": ready["nonce"], "binding": ready["binding"], "text": self.body}
                if fault == "revoked":
                    self.host_config.write_text("{}")
                else:
                    data[fault] = "different"
                channel._write(conn, data, limit)
                self.assertEqual(conn.recv(1), b"")
        self.assertEqual(self.lines(), [])

    def test_unsafe_permissions_symlink_and_foreign_peer_rejected(self):
        state = self.host.syn_home / "agy-sidecar"
        state.symlink_to(self.home)
        self.assertNotEqual(channel.serve(), 0)
        state.unlink()
        self.start()
        state.chmod(0o755)
        self.assertFalse(channel.status()["ready"])
        state.chmod(0o700)
        gate = mock.Mock(return_value=None)
        with mock.patch.object(channel.os, "geteuid", return_value=os.geteuid() + 1):
            self.assertFalse(self.send(gate=gate)["attempted"])
        gate.assert_not_called()
        conn = mock.Mock()
        conn.getsockopt.return_value = struct.pack("III", 0, os.geteuid() + 1, 0)
        with self.assertRaises(PermissionError):
            channel._check_peer(conn)
        self.assertEqual(self.lines(), [])
