"""复用隔离 Sidecar 进程与宿主替身，覆盖派单、回传、历史审计和宿主证据校验。"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import unittest
from unittest import mock

from synapse import adapters, agy_sidecar, bus, cli, host_verifier, protocol
from tests import test_agy_sidecar_delivery as hosted
from tests.test_r15_wrong_session_wait import _append_agy_reply, _append_agy_user
from tests.test_r17_host_verifier_and_runtime import _valid_bundle


class SidecarAudit(unittest.TestCase):
    def setUp(self):
        self.fx = hosted.HostedDelivery()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.home = self.fx.host.syn_home.resolve()
        self.log = self.fx.host.agy_transcript
        self.sid = self.fx.host.agy_target

    def task_path(self, key):
        return self.home / "dispatches" / key / "task.json"

    def task(self, key):
        return json.loads(self.task_path(key).read_text())

    def audit(self, key):
        return cli.main(["audit-receipts", "--id", key])["records"][0]

    def bundle(self, key, delivery):
        # 复用 GUI 验收夹具里的运行态、前后台和草稿观察。移除其输入框证明与旧的目标扫描。
        bundle = _valid_bundle(self.fx.host.home)
        bundle.pop("hostCoverage")
        bundle["runId"] = "isolated-sidecar"
        bundle["target"] = dict(agent="agy", session=self.sid, app="Antigravity", recordId=key)
        bundle["preflight"].update(frontmostBefore="ChatGPT", baseline=delivery["receiptBaseline"])
        bundle["postcheck"].pop("authoritativeScan")
        bundle["postcheck"]["frontmostAfter"] = "ChatGPT"
        bundle["deliveryReceipt"] = {
            k: delivery[k] for k in ("submitObserved", "submitProofFile", "lastInFlightAttemptId",
                                     "expectedSha256", "receiptAnchor", "receiptVerified", "deliveryState")
        }
        bundle["deliveryReceipt"].update(
            via=delivery.get("via", delivery.get("wakeChannel")), agent="agy", session=self.sid,
            receiptId=delivery.get("receiptId", key), composerChannel=False, sendAttemptCount=1,
        )
        return bundle

    def verify(self, bundle):
        return host_verifier.verify_real_host_bundle(bundle, verify_live_store=True)

    def assert_refused(self, key, bundle):
        self.assertEqual(self.audit(key)["deliveryAttribution"], "insufficient_evidence_unverifiable")
        self.assertEqual(self.verify(bundle)["verdict"], "failed")

    def dispatch(self):
        prompt = "test dispatch\n\n1. body"
        prep = bus.prepare(self.fx.caller, self.fx.target, prompt, return_via="inline", wake_mode="app")
        key = prep["task"]
        sent = self.fx.send(prep["marker"] + prompt, task_id=key)
        self.assertTrue(sent["receiptVerified"], sent)
        return key, sent

    def test_dispatch_waiting_inline_then_returned_preserves_independent_forward_evidence(self):
        self.fx.start()
        key, sent = self.dispatch()
        bus.confirm(key, caller_spec=self.fx.caller, no_launch=True)
        task = self.task(key)
        self.assertEqual(task["deliveryState"], "waiting_inline")
        self.assertFalse(task["receiptVerified"])
        delivery = task["dispatchDelivery"]
        self.assertEqual(delivery["receiptId"], sent["receiptId"])
        self.assertIs(delivery["composerChannel"], False)
        path = Path(sent["submitProofFile"])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.parent, self.task_path(key).parent)
        proof = json.loads(path.read_text())
        self.assertEqual(proof["sidecarRequest"], "dispatch:" + key)
        self.assertEqual(proof["claimId"], sent["receiptId"])
        self.assertEqual(proof["transport"], adapters.AGY_SIDECAR)
        self.assertNotIn("test dispatch", path.read_text())
        self.assertFalse(adapters.read_verified_native_submit_proof(str(path))[0])
        bundle = self.bundle(key, delivery)
        src = self.fx.host.home / "fixture.json"
        src.write_text(json.dumps(bundle))
        before = self.snapshot()
        record = self.audit(key)
        self.assertEqual(record["deliveryAttribution"], "confirmed_delivered", record)
        self.assertEqual(record["channelRole"], "task_dispatch_to_target")
        self.assertEqual(record["evidence"]["validSubmitProofFiles"], [path.name])
        command = [sys.executable, "scripts/verify_real_host.py", "--bundle", str(src), "--verify-live-store"]
        proc = subprocess.run(command, capture_output=True, text=True, cwd=Path(__file__).resolve().parents[1])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(all(c["ok"] for c in report["checks"].values()))
        self.assertEqual(report["hostCoverage"]["agy"]["status"], "not_run")
        self.assertEqual(before, self.snapshot())
        _append_agy_reply(self.log, sent["receiptAnchor"] + 1, "answer")
        self.assertEqual(bus.result_of(key, caller_spec=self.fx.caller, wait_seconds=4)["text"], "answer")
        inline = self.audit(key)
        self.assertEqual(inline["deliveryAttribution"], "returned_inline_no_desktop_wake")
        self.assertEqual(inline["dispatchAudit"]["deliveryAttribution"], "confirmed_delivered")
        self.assertTrue(self.verify(bundle)["ok"])
        path.unlink()
        self.assertFalse(self.verify(bundle)["ok"])
        self.assertEqual(self.audit(key)["dispatchAudit"]["deliveryAttribution"], "insufficient_evidence_unverifiable")
        self.assertTrue(cli.main(["audit-receipts", "--id", key, "--only-unconfirmed"])["records"])
        self.fx.assert_writes(1)

    def snapshot(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.home.rglob("*") if p.is_file()}

    def test_wrong_attempt_task_claim_binding_channel_agent_and_proof_mode(self):
        self.fx.start()
        sent = self.fx.send()
        key = sent["receiptId"]
        bundle = self.bundle(key, sent)
        self.assertTrue(self.verify(bundle)["ok"])
        self.assertEqual(self.audit(key)["deliveryAttribution"], "confirmed_delivered")
        path = Path(sent["submitProofFile"])
        original = path.read_bytes()
        proof = json.loads(original)
        for field, value in (
            ("attemptId", "att-ffffffffffff"), ("sidecarRequest", "reply:" + key),
            ("claimId", "send-ffffffffffff"), ("recordId", "send-ffffffffffff"),
            ("session", self.fx.host.agy_other), ("agent", "codex"),
            ("expectedSha256", "f" * 64), ("baselineSha256", "f" * 64), ("exchangeSha256", "e" * 64),
            ("transport", "app"), ("version", 1), ("composerChannel", True),
            ("submitDetail", "submit_unconfirmed_skylight_cleared"), ("submitObserved", 1),
        ):
            with self.subTest(field=field):
                path.write_text(json.dumps({**proof, field: value}))
                self.assert_refused(key, bundle)
        path.write_bytes(original)
        path.chmod(0o644)
        self.assert_refused(key, bundle)
        path.chmod(0o600)
        alias = path.with_name("submit-proof-att-ffffffffffff.json")
        os.link(path, alias)
        self.assert_refused(key, bundle)
        path.unlink()
        path.symlink_to(alias)
        self.assert_refused(key, bundle)
        path.unlink()
        before = self.snapshot()
        self.assert_refused(key, bundle)
        self.assertEqual(self.snapshot(), before)
        alias.rename(path)
        self.assertTrue(self.verify(bundle)["ok"])
        marker = self.home / "agy-sidecar" / protocol.digest(proof["sidecarRequest"])
        marker.write_text("0" * 64)
        self.assert_refused(key, bundle)
        self.assertFalse(bus.wake_retry(key, caller_spec=self.fx.caller)["receiptVerified"])
        self.fx.assert_writes(1)

    def test_foreign_anchor_competing_inflight_and_late_duplicate_never_pass(self):
        self.fx.start()
        sent = self.fx.send()
        key = sent["receiptId"]
        bundle = self.bundle(key, sent)
        claims = self.home / "receipt_claims.json"
        original = claims.read_bytes()
        anchor_key, = json.loads(original)
        claims.write_text(json.dumps({anchor_key: "another"}))
        self.assert_refused(key, bundle)
        claims.write_text("{}")
        self.assert_refused(key, bundle)
        claims.write_bytes(original)
        inflight = self.home / "receipt_inflight.json"
        inflight.write_text(json.dumps({"another": {"storeId": sent["receiptBaseline"]["storeId"],
                                                    "sha256": sent["expectedSha256"]}}))
        self.assert_refused(key, bundle)
        inflight.write_text("{}")
        self.assertTrue(self.verify(bundle)["ok"])
        _append_agy_user(self.log, 12, "test body")
        self.assert_refused(key, bundle)
        self.fx.assert_writes(1)

    def test_missing_ack_or_proof_never_borrows_external_copy_or_replays(self):
        self.fx.start()
        read = agy_sidecar._read

        def tamper(*args):
            response = read(*args)
            if response.get("state") == "accepted":
                response["binding"] = protocol.digest("other")
            return response

        with mock.patch.object(agy_sidecar, "_read", side_effect=tamper):
            sent = self.fx.send()
        self.assertFalse(sent["submitObserved"])
        self.assertFalse(Path(sent["submitProofFile"]).exists())
        key = sent["receiptId"]
        self.assertEqual(self.audit(key)["deliveryAttribution"], "insufficient_evidence_unverifiable")
        self.assertFalse(bus.wake_retry(key, caller_spec=self.fx.caller)["receiptVerified"])
        with mock.patch.object(agy_sidecar, "verified_submission", return_value=None):
            missing = self.fx.send("missing proof")
        self.assertFalse(missing["receiptVerified"] or missing["autoResendAllowed"])
        self.assertFalse(bus.wake_retry(missing["receiptId"], caller_spec=self.fx.caller)["receiptVerified"])
        self.fx.assert_writes(2)

    def test_legacy_dispatch_without_proof_or_copied_gui_proof_refused(self):
        self.fx.start()
        key, sent = self.dispatch()
        task = self.task(key)
        bundle = self.bundle(key, task["dispatchDelivery"])
        proof = Path(sent["submitProofFile"])
        proof.unlink()
        for ref in (task, task["dispatchDelivery"]):
            ref.pop("submitProofFile")
            ref.pop("lastInFlightAttemptId")
        task["dispatchDelivery"].pop("receiptBaseline")
        self.task_path(key).write_text(json.dumps(task))
        self.assert_refused(key, bundle)
        with self.assertRaisesRegex(ValueError, "sidecar_dispatch_unproven"):
            bus.confirm(key, caller_spec=self.fx.caller, no_launch=True)
        gui = _valid_bundle(self.fx.host.home)["deliveryReceipt"]
        gui_proof = json.loads(Path(gui["submitProofFile"]).read_text())
        gui_proof["expectedSha256"] = sent["expectedSha256"]
        proof.write_text(json.dumps(gui_proof))
        proof.chmod(0o600)
        self.assert_refused(key, bundle)
        self.fx.assert_writes(1)

    def test_unknown_channel_embedded_or_conflicting_proof_and_wrong_record_fail(self):
        self.fx.start()
        sent = self.fx.send()
        bundle = self.bundle(sent["receiptId"], sent)
        for section, field, value in (
            ("target", "recordId", "send-000000000000"), ("target", "app", "ChatGPT"),
            ("deliveryReceipt", "via", "app_unknown"), ("deliveryReceipt", "via", "app"),
            ("deliveryReceipt", "wakeChannel", "app"), ("deliveryReceipt", "composerChannel", True),
            ("deliveryReceipt", "receiptAnchor", 123), ("deliveryReceipt", "sendAttemptCount", 2),
            ("deliveryReceipt", "lastInFlightAttemptId", "att-ffffffffffff"),
            ("deliveryReceipt", "submitProof", {"submitObserved": True, "expectedSha256": sent["expectedSha256"]}),
            ("preflight", "attachmentsCount", 1), ("postcheck", "focusStolen", True),
            ("postcheck", "residueObserved", True),
        ):
            with self.subTest(field=field):
                copy_bundle = copy.deepcopy(bundle)
                copy_bundle[section][field] = value
                self.assertFalse(self.verify(copy_bundle)["ok"])
        self.fx.assert_writes(1)

    def test_sidecar_result_is_independent_from_forward_gui_attempt(self):
        self.fx._check_return(drop_ack=False)
        path, = self.home.glob("dispatches/*/task.json")
        task = json.loads(path.read_text())
        self.assertEqual(task["deliveryKind"], "result")
        self.assertEqual(task["wakeChannel"], adapters.AGY_SIDECAR)
        self.assertNotEqual(task["dispatchDelivery"]["via"], adapters.AGY_SIDECAR)
        key = task["task"]
        bundle = self.bundle(key, task)
        record = self.audit(key)
        self.assertEqual(record["channelRole"], "task_wake_to_caller")
        self.assertEqual(record["deliveryAttribution"], "confirmed_delivered", record)
        self.assertTrue(self.verify(bundle)["ok"])
        Path(task["submitProofFile"]).unlink()
        self.assert_refused(key, bundle)
        self.assertFalse(bus.wake_retry(key, caller_spec=self.fx.target)["receiptVerified"])
        self.assertEqual((self.fx.host.home / "count").read_text(), "1\n")

    def test_legacy_wire_header_and_reply_role_are_preserved(self):
        self.fx.start()
        first = self.fx.send("start", new_conversation=True)
        result = bus.reply_message(first["messageId"], "second", caller_spec=self.fx.caller, mode="app")
        self.assertTrue(result["receiptVerified"], result)
        key = result["receiptId"]
        proof = json.loads(Path(result["submitProofFile"]).read_text())
        self.assertEqual(set(proof["header"]), {"session", "id", "sha", "expires"})
        self.assertEqual(proof["sidecarRequest"], "reply:" + key)
        self.assertEqual(self.audit(key)["deliveryAttribution"], "confirmed_delivered")
        self.assertTrue(self.verify(self.bundle(key, result))["ok"])
        self.fx.assert_writes(2)

    def test_delayed_unique_input_is_readonly_until_explicit_recheck(self):
        self.fx.start()
        self.fx.mode.write_text("late")
        sent = self.fx.send()
        key = sent["receiptId"]
        self.assertFalse(sent["receiptVerified"])
        self.assertEqual(self.audit(key)["deliveryAttribution"], "insufficient_evidence_unverifiable")
        _append_agy_user(self.log, 11, "test body")
        before = self.snapshot()
        self.assertEqual(self.audit(key)["deliveryAttribution"], "verifiable_delivered_readonly")
        self.assertEqual(before, self.snapshot())
        self.assertTrue(bus.wake_retry(key, caller_spec=self.fx.caller)["receiptVerified"])
        self.assertEqual(self.audit(key)["deliveryAttribution"], "confirmed_delivered")
        self.fx.assert_writes(1)

    def test_proof_write_failure_never_retries_or_relabels_gui(self):
        self.fx.start()
        with mock.patch.object(agy_sidecar.agy_sidecar_config, "_publish", side_effect=OSError):
            sent = self.fx.send()
        self.assertEqual(sent["deliveryState"], "submitted_unconfirmed")
        self.assertFalse(sent["autoResendAllowed"] or sent["submitObserved"])
        key = sent["receiptId"]
        self.assertFalse(bus.wake_retry(key, caller_spec=self.fx.caller)["receiptVerified"])
        self.assertEqual(self.audit(key)["deliveryAttribution"], "insufficient_evidence_unverifiable")
        self.fx.assert_writes(1)
