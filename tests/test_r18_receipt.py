"""真实长文的脱敏结构重放。只使用临时 SQLite、rollout、证明和认领账本。"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synapse import adapters, bus, protocol, receipt, receipt_audit
from tests.test_r15fix_richtext_residue import SANITIZED_1007_TEXT
from tests.test_r16live_incident_p0 import _write_native_proof
from tests.test_synapse import _append_jsonl, _init_codex_thread

SESSION = "00000000-aaaa-7000-8000-000000000018"
TURN = "00000000-bbbb-7000-8000-000000000018"
ATTEMPT = "att-180000000001"
RECORD = "send-180000000001"


def _recorded_lists() -> tuple[str, str]:
    # 仅取现场各段长度、序号和缩进布局。正文复用 R15，转义预期独立列出。
    lengths = [214, 0, 47, 57, 46, 45, 47, 54, 59, 58, 47, 244, 77]
    prefixes = ["", "", "1. ", "   - ", "   - ", "   - ", "2. ", "   - ", "   - ", "   - ", "3. ", "   - ", "4. "]
    wire = ["", "", "1\\. ", "&#x20;  \\- ", "&#x20;  \\- ", "&#x20;  \\- ",
            "2\\. ", "&#x20;  \\- ", "&#x20;  \\- ", "&#x20;  \\- ", "3\\. ", "&#x20;  \\- ", "4\\. "]
    material = "".join(c for c in SANITIZED_1007_TEXT if c.isalnum()) * 2
    lines = [material[i:i + n - len(prefix)] for i, (n, prefix) in enumerate(zip(lengths, prefixes))]
    return ("\n".join(p + s for p, s in zip(prefixes, lines)),
            "\n".join(p + s for p, s in zip(wire, lines)) + "\n")


BODY, RAW = _recorded_lists()
SHA = protocol.digest(BODY)
META = "internal_chat_message_metadata_passthrough"


def _pair(raw: str, label: str = "next") -> list[dict]:
    return [
        {"type": "response_item", "payload": {
            "type": "message", "role": "user", "id": "msg_" + label,
            "content": [{"type": "input_text", "text": raw}],
            META: {"turn_id": TURN, "content_item_kinds": ["user.text"],
                   "content_item_metadata": [{"provenance": {"type": "user"}}]},
        }},
        {"type": "event_msg", "payload": {
            "type": "item_completed", "thread_id": SESSION, "turn_id": TURN,
            "item": {"type": "UserMessage", "id": label, "client_id": "client_" + label,
                     "content": [{"type": "text", "text": raw, "text_elements": []}]},
        }},
    ]


class R18ReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="synapse-r18-receipt-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.home = root / "synapse"
        env = mock.patch.dict(os.environ, {
            "HOME": str(root), "SYNAPSE_HOME": str(self.home), "CODEX_HOME": str(root / "codex"),
            "SYNAPSE_DISABLE_LAUNCHCTL": "1", "SYNAPSE_NOTIFICATION_SINK": str(root / "notifications"),
        })
        env.start()
        self.addCleanup(env.stop)
        for name in ("wake_caller", "_run"):
            guard = mock.patch.object(adapters, name, side_effect=AssertionError("unexpected send"))
            guard.start()
            self.addCleanup(guard.stop)
        self.file = _init_codex_thread(root / "codex", SESSION)
        self.header = [
            {"type": "session_meta", "payload": {
                "id": SESSION, "session_id": SESSION, "originator": "Codex Desktop", "thread_source": "user",
            }},
            {"type": "event_msg", "payload": {
                "type": "task_started", "turn_id": TURN, "root_turn_id": TURN,
                "turn_attribution": {"turn_id": TURN, "turn_trigger": "composer", "root_turn_id": TURN,
                                     "parent_turn_id": None, "initiating_agent_path": None},
            }},
            *_pair("first\n", "first"),
        ]
        self.append(self.header)
        self.base = receipt.capture_session_baseline("codex", SESSION, adapters)
        self.assertEqual(self.base["baseline"]["line"], 4)
        self.dir = self.home / "dispatches" / RECORD
        self.dir.mkdir(parents=True, mode=0o700)
        self.dir.parent.chmod(0o700)
        self.proof = self.dir / f"submit-proof-{ATTEMPT}.json"
        self.claims = self.home / "receipt_claims.json"

    def append(self, rows: list[dict]) -> None:
        for row in rows:
            _append_jsonl(self.file, row)

    def prove(self, **kwargs) -> None:
        _write_native_proof(self.proof, attempt_id=ATTEMPT, text=BODY, app="ChatGPT", **kwargs)

    def verify(self, **kwargs) -> dict:
        opts = dict(claim_id=RECORD, timeout=0, composer_channel=True, expected_sha=SHA,
                    submit_proof_file=str(self.proof), attempt_id=ATTEMPT)
        opts.update(kwargs)
        return receipt.verify_session_receipt("codex", SESSION, self.base, "", adapters, **opts)

    def task(self) -> dict:
        return {
            "task": RECORD, "mode": "send", "status": "unknown", "deliveryState": "submitted_unconfirmed",
            "receiptBaseline": self.base, "targetAgent": "codex", "targetSession": SESSION,
            "expectedSha256": SHA, "lastInFlightAttemptId": ATTEMPT, "submitProofFile": str(self.proof),
            "wakeChannel": "app_bg_skylight", "submitObserved": False, "autoResendAllowed": False,
        }

    def test_replay_inserted_message_requires_own_proof_even_after_first_user_before_baseline(self):
        self.assertEqual((len(BODY), len(RAW)), (1007, 1054))
        self.assertEqual((RAW.count("&#x20;"), RAW.count("\\- "), RAW.count("\\. ")), (7, 7, 4))
        self.assertEqual(receipt.codex_composer_unescape(RAW), BODY)
        self.append(_pair(RAW))
        scan = receipt.find_authoritative_matches("codex", SESSION, self.base, "", adapters,
                                                  expected_sha=SHA, composer_channel=True)
        self.assertEqual(scan["matchModes"], {5: "composer_prosemirror_in_turn"})
        self.assertFalse(self.claims.exists())
        missing = self.verify()
        self.assertEqual(missing["receiptDetail"], "unproven_submit_cannot_claim_external_match")
        self.assertFalse(missing["autoResendAllowed"])
        self.assertFalse(self.claims.exists())
        self.prove()
        self.assertFalse(self.verify(composer_channel=False)["receiptVerified"])
        self.assertFalse(self.verify(attempt_id=None)["receiptVerified"])
        self.assertFalse(self.verify(attempt_id="att-other")["receiptVerified"])
        self.assertFalse(self.verify(claim_id="send-180000000099")["receiptVerified"])
        self.assertFalse(self.claims.exists())
        verified = self.verify()
        self.assertTrue(verified["receiptVerified"])
        self.assertEqual(verified["receiptAnchor"], 5)
        self.assertFalse(verified["autoResendAllowed"])
        self.assertEqual(self.verify()["receiptAnchor"], 5)
        self.assertEqual(list(json.loads(self.claims.read_text()).values()), [RECORD])
        self.assertFalse(self.verify(claim_id="other")["receiptVerified"])

    def test_stale_turn_missing_metadata_or_conflicting_pair_cannot_borrow_trigger(self):
        for case in ("ended", "aborted", "cli", "no_start", "no_meta", "wrong_turn", "non_user",
                     "wrong_thread", "other_client", "changed", "multimodal", "subagent", "missing_pair", "gap"):
            with self.subTest(case=case):
                rows = copy.deepcopy(self.header) + _pair(RAW)
                message, event = rows[-2]["payload"], rows[-1]["payload"]
                if case in ("ended", "aborted"):
                    rows.insert(4, {"type": "event_msg", "payload": {
                        "type": "task_complete" if case == "ended" else "turn_aborted",
                    }})
                elif case == "cli":
                    rows[1]["payload"]["turn_attribution"]["turn_trigger"] = "cli"
                elif case == "no_start":
                    rows[1] = {"type": "event_msg", "payload": {"type": "token_count"}}
                elif case == "no_meta":
                    message.pop(META)
                elif case == "wrong_turn":
                    message[META]["turn_id"] = "other"
                elif case == "non_user":
                    message[META]["content_item_metadata"][0]["provenance"]["type"] = "system"
                elif case == "wrong_thread":
                    event["thread_id"] = "other"
                elif case == "other_client":
                    event["item"].pop("client_id")
                elif case == "changed":
                    event["item"]["content"][0]["text"] += "x"
                elif case == "multimodal":
                    message["content"].append({"type": "input_image"})
                elif case == "subagent":
                    rows[1]["payload"]["turn_attribution"]["parent_turn_id"] = "other"
                elif case == "missing_pair":
                    rows.pop()
                elif case == "gap":
                    rows.insert(-1, {"type": "event_msg", "payload": {"type": "token_count"}})
                self.assertEqual(receipt.codex_message_matches(
                    list(enumerate(rows, 1)), SESSION, 4, SHA, composer_channel=True,
                ), {})

    def test_exact_bytes_differing_whitespace_and_inline_literals(self):
        inline = "literal &#x20;  \\- item 1\\. text\n&#x20; text\nnot\\.a.list\n\\- inline\n"
        self.assertEqual(receipt.codex_composer_unescape(inline), inline[:-1])
        for variant in (RAW[:128], RAW[:-1], RAW + "\n", RAW.replace("\n\n", "\n"), RAW.replace("1\\. ", "1. "),
                        RAW.replace("&#x20;  ", "&#x20; "), RAW.replace("&#x20;", "&#32;"),
                        RAW.replace("&#x20;  ", "&#x20;\t"), RAW[:-2] + "!\n"):
            self.assertNotEqual(receipt.codex_composer_unescape(variant), BODY)
        self.append([self.header[1], *_pair(RAW)])
        self.assertFalse(self.verify()["receiptVerified"])
        self.prove()
        self.assertEqual(self.verify()["receiptMatchMode"], "composer_prosemirror_list")
        exact = receipt.find_authoritative_matches("codex", SESSION, self.base, RAW, adapters)
        self.assertEqual(exact["matchModes"], {6: "exact_sha256"})

    def test_cross_restart_requires_unchanged_store_and_unambiguous_attempt(self):
        self.append(_pair(RAW))
        self.prove()
        stale = copy.deepcopy(self.base)
        stale["storeFingerprint"]["prefixSha256"] = "f" * 64
        self.assertEqual(receipt.verify_session_receipt(
            "codex", SESSION, stale, BODY, adapters, claim_id=RECORD, composer_channel=True,
            submit_proof_file=str(self.proof), attempt_id=ATTEMPT, timeout=0,
        )["receiptDetail"], "receipt_store_changed")
        record = self.task()
        self.assertEqual(receipt.codex_proof_binding(self.dir, record, {
            "lastInFlightAttemptId": "att-other",
        }), (None, None))
        record["inFlightAttempt"] = {"attemptId": "att-new", "stage": "write_in_flight"}
        self.assertEqual(receipt.codex_proof_binding(self.dir, record), (None, None))
        self.assertFalse(self.claims.exists())
        self.append(_pair(RAW, "duplicate"))
        self.assertEqual(self.verify()["receiptDetail"], "duplicate_receipt_detected")
        self.assertFalse(self.claims.exists())

    def test_foreign_or_invalid_proof_never_creates_claim(self):
        self.append(_pair(RAW))
        for fields in ({"attemptId": "att-previous"}, {"expectedSha256": "0" * 64}, {"app": "Other"},
                       {"submitObserved": False}, {"submitDetail": "submit_unconfirmed"}, {"version": 0}):
            with self.subTest(fields=fields):
                self.prove(extra=fields)
                self.assertFalse(self.verify()["receiptVerified"])
        self.prove(mode=0o644)
        self.assertFalse(self.verify()["receiptVerified"])
        self.prove()
        copy_path = self.proof.with_suffix(".copy")
        self.proof.rename(copy_path)
        self.proof.symlink_to(copy_path)
        self.assertFalse(self.verify()["receiptVerified"])
        self.assertFalse(self.claims.exists())

    def test_concurrent_and_late_duplicate_stay_unconfirmed(self):
        self.prove()
        self.append(_pair(RAW))
        receipt.register_inflight("other", "codex", SESSION, BODY, self.base)
        self.assertEqual(self.verify()["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")
        receipt.unregister_inflight("other")
        self.assertTrue(self.verify()["receiptVerified"])
        self.append(_pair(RAW, "late"))
        self.assertEqual(self.verify()["receiptDetail"], "late_duplicate_detected")
        self.assertEqual(len(json.loads(self.claims.read_text())), 1)

    def test_crash_then_delayed_proof_rechecks_only(self):
        self.append(_pair(RAW))
        rec = self.task()
        rec["inFlightAttempt"] = {
            "attemptId": ATTEMPT, "submitProofFile": str(self.proof), "stage": "write_in_flight",
            "targetAgent": "codex", "targetSession": SESSION, "expectedSha256": SHA, "receiptBaseline": self.base,
            "claimId": RECORD, "wakeChannel": "app", "composerChannel": True,
        }
        (self.dir / "task.json").write_text(json.dumps(rec))
        first = bus._recheck_one_way(RECORD)
        self.assertFalse(first["receiptVerified"])
        self.assertFalse(first["autoResendAllowed"])
        self.assertFalse(self.claims.exists())
        self.prove()
        result = bus._recheck_one_way(RECORD)
        self.assertTrue(result["receiptVerified"])
        self.assertEqual(result["receiptAnchor"], 5)
        self.assertFalse(result["autoResendAllowed"])
        self.assertEqual(bus._recheck_one_way(RECORD)["receiptAnchor"], 5)

    def test_write_in_flight_alone_never_claims_external_exact_match(self):
        self.append(_pair(BODY))
        rec = self.task()
        rec["inFlightAttempt"] = {
            "stage": "write_in_flight", "attemptId": ATTEMPT, "submitProofFile": str(self.proof),
            "claimId": RECORD, "wakeChannel": "app", "composerChannel": True,
        }
        (self.dir / "task.json").write_text(json.dumps(rec))
        result = bus._recheck_one_way(RECORD)
        self.assertFalse(result["receiptVerified"])
        self.assertFalse(result["autoResendAllowed"])
        self.assertFalse(self.claims.exists())

    def test_result_recovery_and_recheck_share_proof(self):
        self.append(_pair(RAW))
        task = self.task()
        task_id = "a" * 32
        self.dir = self.dir.parent / task_id
        self.dir.mkdir(mode=0o700)
        self.proof = self.dir / self.proof.name
        task.update(task=task_id, callerAgent="codex", callerSession=SESSION, targetAgent="agy",
                    lastWakeMessage=BODY, event="stop", submitProofFile=str(self.proof))
        self.prove()
        self.assertTrue(bus._converge_unconfirmed_delivery_locked(task, source="test")["receiptVerified"])
        self.assertTrue(bus._recheck_wake(task, None)["receiptVerified"])
        self.assertEqual(list(json.loads(self.claims.read_text()).values()), [task_id])

    def test_audit_never_resigns_history_or_trusts_another_attempt(self):
        self.append(_pair(RAW))
        t = self.task()
        (self.dir / "task.json").write_text(json.dumps(t))

        def audit() -> str:
            def snapshot():
                return {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
            before = snapshot()
            result = receipt_audit.audit_single_record(RECORD, synapse_home=self.home)
            self.assertEqual(snapshot(), before)
            self.assertFalse(result["canBackSign"])
            self.assertEqual(result["evidence"]["authoritativeScan"]["anchors"], [5])
            return result["deliveryAttribution"]

        self.assertEqual(audit(), "insufficient_evidence_unverifiable")
        _write_native_proof(self.dir / "submit-proof-att-old.json", attempt_id="att-old", text=BODY, app="ChatGPT")
        self.assertEqual(audit(), "insufficient_evidence_unverifiable")
        self.prove(mode=0o644)
        self.assertEqual(audit(), "insufficient_evidence_unverifiable")
        self.prove()
        self.assertEqual(audit(), "verifiable_delivered_readonly")
        self.assertFalse(self.claims.exists())
        receipt.register_inflight("other", "codex", SESSION, BODY, self.base)
        self.assertEqual(audit(), "insufficient_evidence_unverifiable")
        receipt.unregister_inflight("other")
        self.claims.write_text(json.dumps({self.base["storeId"] + ":5": "other"}))
        self.assertEqual(audit(), "insufficient_evidence_unverifiable")
