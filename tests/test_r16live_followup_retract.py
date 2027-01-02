"""受保护精确残文撤回回归：原单绑定、零归一化、禁改 App、失败单规范租约防重放、超时未知态及原生底层阻断捷径。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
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

from synapse import adapters, bus, cli, config as cfg_mod, receipt


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _append_jsonl(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


class TestR16FollowupProtectedRetract(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="syn-r16f-retract-")
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.syn_home = self.home / ".agent-synapse"
        self.codex_home = self.home / ".codex"
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.syn_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)

        self.codex_sess = "00000000-0000-4000-8000-000000000001"
        self.rollout = self.codex_home / "sessions" / "2027" / "01" / "01" / f"rollout-2027-01-01T00-00-00-{self.codex_sess}.jsonl"
        _append_jsonl(self.rollout, {"type": "session_meta", "payload": {"id": self.codex_sess}})
        _append_jsonl(self.rollout, {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "seed"}]}})
        db_path = self.codex_home / "state_5.sqlite"
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("create table threads (id text primary key, rollout_path text)")
            conn.execute("insert into threads values (?, ?)", (self.codex_sess, str(self.rollout)))
        (self.codex_home / "session_index.jsonl").write_text(
            json.dumps({"id": self.codex_sess, "thread_name": "agent-synapse"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        self.env_patch = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "SYNAPSE_HOME": str(self.syn_home),
            "CODEX_HOME": str(self.codex_home),
            "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            "SYNAPSE_DISABLE_OS_NOTIFICATIONS": "1",
            "SYNAPSE_NOTIFICATION_SINK": str(self.root / "sink.jsonl"),
        })
        self.env_patch.start()
        cfg_mod.set_wake_mode("codex", "app")

        self.line0 = "【同构样本-0001】本段用于隔离验证富文本段落树空行还原与受保护精确撤回逻辑，严格保持九十四字符首行长度、空段落与十六字符末段结构，不依赖任何真实私有会话或现场正文内容并逐字节严格核验。"
        self.p2 = "1. 三项结构校验样本（合成 +"
        self.assertEqual((len(self.line0), len(self.p2)), (94, 16))
        self.full_text = self.line0 + "\n\n" + self.p2 + " 余下合成正文"
        self.prefix112 = self.full_text[:112]
        self.top111 = self.line0 + "\n" + self.p2
        self.full_sha = _sha256(self.full_text)
        self.res_sha = _sha256(self.prefix112)
        self.top_sha = _sha256(self.top111)
        self.conv_id = "conv-1122334455667788"
        self.msg_id = "msg-1122334455667788"
        self.rid = "send-aabbccddeeff"
        self.claim_token = "SYN-RETRACT-01"

    def tearDown(self) -> None:
        self.env_patch.stop()
        self._tmp.cleanup()

    def _write_failed_residue_record(
        self,
        *,
        status: str = "unsubmitted_residue",
        submit_obs: bool = False,
        task_submit_obs: bool = False,
        verified: bool = False,
        conv_id: str | None = None,
        msg_id: str | None = None,
        target_sess: str | None = None,
        updated_at: int | None = None,
        corrupt_store_id: str | None = None,
        saved_app: str = "ChatGPT",
        write_conversation: bool = True,
    ) -> tuple[Path, Path]:
        base = receipt.capture_session_baseline("codex", self.codex_sess, adapters)
        if corrupt_store_id:
            base["storeId"] = corrupt_store_id
        disp_root = self.syn_home / "dispatches"
        disp_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(disp_root, 0o700)
        rdir = disp_root / self.rid
        rdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(rdir, 0o700)
        now = int(time.time()) if updated_at is None else updated_at
        eff_conv = conv_id or self.conv_id
        eff_msg = msg_id or self.msg_id
        eff_sess = target_sess or self.codex_sess
        trec = {
            "task": self.rid,
            "mode": "send",
            "callerAgent": "agy",
            "callerSession": "00000000-0000-4000-8000-000000000002",
            "targetAgent": "codex",
            "targetSession": eff_sess,
            "wakeMode": "app",
            "resolvedWakeMode": "app",
            "status": status,
            "deliveryState": status,
            "receiptVerified": verified,
            "submitObserved": task_submit_obs,
            "autoResendAllowed": False,
            "expectedSha256": self.full_sha,
            "conversationId": eff_conv,
            "messageId": eff_msg,
            "receiptBaseline": base,
            "createdAt": now,
            "updatedAt": now,
            "routePolicy": {"effectiveApp": saved_app, "configuredApp": saved_app, "effectiveMode": "app"},
        }
        rrec = {
            "receiptId": self.rid,
            "agent": "codex",
            "session": eff_sess,
            "receiptBaseline": base,
            "status": status,
            "expectedSha256": self.full_sha,
            "submitObserved": submit_obs,
            "wakeChannel": "app",
            "conversationId": eff_conv,
            "messageId": eff_msg,
        }
        tpath = rdir / "task.json"
        rpath = rdir / "receipt.json"
        tpath.write_text(json.dumps(trec, ensure_ascii=False, indent=2), encoding="utf-8")
        rpath.write_text(json.dumps(rrec, ensure_ascii=False, indent=2), encoding="utf-8")
        if write_conversation:
            cdir = self.syn_home / "conversations"
            cdir.mkdir(mode=0o700, parents=True, exist_ok=True)
            cobj = {
                "conversationId": eff_conv,
                "messages": [
                    {
                        "messageId": eff_msg,
                        "kind": "message",
                        "from": "agy:00000000-0000-4000-8000-000000000002",
                        "to": f"codex:{eff_sess}",
                        "taskId": self.rid,
                    }
                ],
            }
            (cdir / f"{eff_conv}.json").write_text(json.dumps(cobj, ensure_ascii=False, indent=2), encoding="utf-8")
        return tpath, rpath

    def _base_kwargs(self, **overrides: object) -> dict:
        kw: dict = {
            "conversation_id": self.conv_id,
            "expected_message_id": self.msg_id,
            "target_spec": f"codex:{self.codex_sess}",
            "payload_text": self.full_text,
            "expected_full_sha256": self.full_sha,
            "expected_residue_sha256": self.res_sha,
            "expected_residue_len": 112,
            "expected_top_sha256": self.top_sha,
            "expected_paragraph_lengths": [94, 0, 16],
            "max_receipt_age_seconds": 86400.0,
            "claim_token": self.claim_token,
        }
        kw.update(overrides)
        return kw

    def test_prepared_wait_dispatch_retract_requires_matching_conversation_ledger_and_unchanged_session(self) -> None:
        # 真实候投任务只有 task.json；它的 routePolicy 指向回传方，而派单消息指定目标。
        rid, session = "b" * 32, "00000000-0000-4000-8000-000000000002"
        fake = "Synapse-Isolated-" + rid
        cfg_mod.set_wake_mode("agy", "app")
        cfg_mod.set_agent_app("agy", fake)
        brain = self.home / ".gemini" / "antigravity" / "brain"
        transcript = brain / session / ".system_generated/logs/transcript_full.jsonl"
        _append_jsonl(transcript, {"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>seed</USER_REQUEST>"})
        os.environ["AGY_BRAIN_DIR"] = str(brain)
        with sqlite3.connect(brain.parent / "conversation_summaries.db") as db:
            db.execute("CREATE TABLE conversation_summaries(conversation_id TEXT, title TEXT)")
            db.execute("INSERT INTO conversation_summaries VALUES (?, ?)", (session, "Fixture"))
        baseline = receipt.capture_session_baseline("agy", session, adapters)
        marker, prompt = f"[synapse:{rid}]\n\n", "这是合成验收正文与其余测试字符"
        body = marker + prompt
        prefix = body[:49]
        target_dir = self.syn_home / "dispatches" / rid
        target_dir.mkdir(parents=True)
        proof = target_dir / "submit-proof-att-123456abcdef.json"
        claim = "send-123456abcdef"
        now = int(time.time())
        state = dict(status="unsubmitted_residue", deliveryState="unsubmitted_residue", receiptVerified=False,
                     autoResendAllowed=False, wakeChannel="app", conversationId=self.conv_id)
        task = dict(state, protocol="agent-synapse-v1", task=rid, submitObserved=False, residueObserved=True,
                    dispatchUnconfirmedReadonly=True, marker=marker, expectedSha256=_sha256(body), sha256=_sha256(body),
                    dispatchMessageId=self.msg_id, callerAgent="codex", callerSession=self.codex_sess,
                    targetAgent="agy", targetSession=session, routePolicy={"effectiveApp": "ChatGPT"},
                    updatedAt=now, sendAttemptedAt=now, receiptBaseline=baseline,
                    lastInFlightClaimId=claim, lastInFlightAttemptId="att-123456abcdef", submitProofFile=str(proof.resolve()))
        message = dict(state, messageId=self.msg_id, taskId=rid, kind="task_dispatch",
                       to=f"agy:{session}", bodySha256=_sha256(prompt),
                       routePolicy=dict(allowed=True, agent="agy", effectiveMode="app", effectiveApp=fake))
        message["from"] = f"codex:{self.codex_sess}"
        inflight = dict(agent="agy", session=session, storeId=baseline["storeId"], sha256=_sha256(body))
        conv_path = self.syn_home / "conversations" / (self.conv_id + ".json")
        conv_path.parent.mkdir(exist_ok=True)
        task_path = target_dir / "task.json"
        inflight_path = self.syn_home / "receipt_inflight.json"

        def save() -> None:
            task_path.write_text(json.dumps(task))
            conv_path.write_text(json.dumps({"messages": [message]}))
            inflight_path.write_text(json.dumps({claim: inflight}))

        def check(**extra: object) -> dict:
            options = dict(target_spec="agy:" + session, payload_text=body, expected_full_sha256=_sha256(body),
                           expected_residue_sha256=_sha256(prefix), expected_top_sha256=_sha256(prefix),
                           expected_residue_len=49, expected_paragraph_lengths=[42, 0, 5], dry_run=True)
            options.update(extra)
            return bus.retract_verified_residue(rid, **self._base_kwargs(**options))

        save()
        before = [f.read_bytes() for f in (task_path, conv_path, inflight_path)]
        with mock.patch.object(adapters, "_run") as run:
            for obj, key, value in [
                (task, "submitObserved", True), (task, "dispatchMessageId", "msg-other"),
                (task, "autoResendAllowed", True), (task, "receiptVerified", True),
                (task, "residueObserved", False), (task, "lastInFlightClaimId", "unknown"),
                (message, "bodySha256", _sha256("else")), (message, "kind", "message"),
                (message, "receiptVerified", True), (message, "to", "agy:other"),
                (inflight, "session", "other"), (inflight, "sha256", "0" * 64),
            ]:
                with self.subTest(key=key):
                    with mock.patch.dict(obj, {key: value}):
                        save()
                        self.assertFalse(check()["ok"])
            save()
            self.assertFalse(check(app_name="ChatGPT")["ok"])
            self.assertFalse(check(expected_residue_len=42, expected_residue_sha256=_sha256(marker[:42]),
                                   expected_top_sha256=_sha256(marker[:42]), expected_paragraph_lengths=[42])["ok"])
            proof.write_text("{}")
            self.assertFalse(check()["ok"])
            proof.unlink()
            run.assert_not_called()

        # 仅用隔离目录和不存在的 App。真实原生参数校验通过才会走到找不到应用。
        native = ROOT / "dist/synapse-gui"
        os.environ["SYNAPSE_GUI_BIN"] = str(native)
        original = adapters._run
        def compare(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            self.assertEqual(cmd[cmd.index("--app")+1], fake)
            private = Path(cmd[cmd.index("--file")+1])
            self.assertEqual(private.stat().st_mode & 0o777, 0o600)
            self.assertEqual(private.read_bytes(), body.encode())
            for flag, value in [("--session", "Other"), ("--expected-sha256", "a" * 64),
                                ("--app", fake + "-other"), ("--message-id", "msg-1234")]:
                altered = list(cmd)
                altered[altered.index(flag)+1] = value
                result = original(altered, timeout=timeout)
                self.assertIn("retract_blocked_prepared_dispatch_mismatch", result.stdout)
            with mock.patch.dict(inflight, {"sha256": "0" * 64}):
                save()
                self.assertIn("retract_blocked_prepared_dispatch_mismatch", original(cmd, timeout=timeout).stdout)
            save()
            return original(cmd, timeout=timeout)
        with mock.patch.object(adapters, "_run", side_effect=compare):
            self.assertEqual(check()["detail"], "app_not_running")
        self.assertFalse(any(self.syn_home.glob(".retract-*")))
        self.assertFalse((target_dir / "receipt.json").exists())
        self.assertEqual(before, [f.read_bytes() for f in (task_path, conv_path, inflight_path)])
        # 重新授权后按原中止记录的摘要约束唯一次数，不覆盖原件。
        prior = self.syn_home / "retract-claims" / f"{rid}.json"
        prior.parent.mkdir(exist_ok=True)
        retry = prior.with_name(rid + ".focus-retry.json")
        abort = dict(version=2, state="aborted_before_delete", detail="retract_aborted_focus_changed",
                     receiptId=rid, conversationId=self.conv_id, messageId=self.msg_id, expectedSha256=_sha256(prefix),
                     claimToken="old-attempt", deleted=False, verifiedEmpty=False,
                     selectionVerified=False, targetInBackground=True)
        def previous(**overrides: object) -> str:
            raw = json.dumps({**abort, **overrides})
            prior.write_text(raw)
            prior.chmod(0o600)
            return _sha256(raw)
        valid = previous()
        with mock.patch.object(adapters, "_run") as run:
            self.assertEqual(check(dry_run=False)["detail"], "preflight_retract_already_consumed")
            for altered in [{"deleted": True}, {"deleted": 0}, {"state": "unknown"}, {"verifiedEmpty": True},
                            {"claimToken": self.claim_token}, {"targetInBackground": False}, {"selectionVerified": True},
                            {"receiptId": "c" * 32}, {"messageId": "another"}, {"detail": "unknown"}]:
                digest = previous(**altered)
                self.assertFalse(check(reauthorized_focus_abort_sha256=digest)["ok"])
            previous()
            self.assertFalse(check(reauthorized_focus_abort_sha256="0"*64)["ok"])
            for options in [{}, {"reauthorized_focus_abort_sha256": valid, "visit_in_background": True},
                            {"reauthorized_focus_abort_sha256": "0" * 64}]:
                self.assertEqual(check(reauthorized_start_caret=True, **options)["detail"],
                                 "retract_focus_abort_proof_invalid")
            retry.write_text("{}")
            self.assertFalse(check(reauthorized_focus_abort_sha256=valid)["ok"])
            retry.unlink()
            run.assert_not_called()
        proof_bytes = prior.read_bytes()
        with mock.patch.object(adapters, "_run", wraps=original) as dispatched:
            self.assertEqual(check(reauthorized_focus_abort_sha256=valid)["detail"], "app_not_running")
            argv = dispatched.call_args.args[0]
            self.assertEqual(argv[argv.index("--reauthorize-focus-abort")+1], valid)
            self.assertNotIn("--reauthorize-start-caret", argv)
            self.assertEqual(check(reauthorized_focus_abort_sha256=valid, reauthorized_start_caret=True)["detail"],
                             "app_not_running")
            self.assertIn("--reauthorize-start-caret", dispatched.call_args.args[0])
        self.assertEqual(prior.read_bytes(), proof_bytes)
        self.assertFalse(retry.exists())
        _append_jsonl(transcript, {"step_index": 2, "type": "USER_INPUT", "content": "<USER_REQUEST>changed</USER_REQUEST>"})
        with mock.patch.object(adapters, "_run") as run:
            self.assertEqual(check()["detail"], "retract_blocked_target_advanced")
            run.assert_not_called()

    def test_01_strict_binding_no_optional_bypass_no_app_override_and_zero_history_mutation(self) -> None:
        tpath, rpath = self._write_failed_residue_record()

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=AssertionError("blocked_must_not_invoke_gui")):
            # 1) 缺消息 ID / 缺载荷 / 缺 top_sha / 缺段落长度 / 非法时效 / 非法 token 均拒
            r_miss_msg = bus.retract_verified_residue(self.rid, **self._base_kwargs(expected_message_id=""))
            self.assertEqual(r_miss_msg["detail"], "missing_conversation_or_message_id")
            r_miss_pay = bus.retract_verified_residue(self.rid, **self._base_kwargs(payload_text=""))
            self.assertEqual(r_miss_pay["detail"], "missing_payload_text")
            r_bad_top = bus.retract_verified_residue(self.rid, **self._base_kwargs(expected_top_sha256=""))
            self.assertEqual(r_bad_top["detail"], "invalid_sha256_spec")
            r_bad_para = bus.retract_verified_residue(self.rid, **self._base_kwargs(expected_paragraph_lengths=[]))
            self.assertEqual(r_bad_para["detail"], "invalid_paragraph_lengths")
            r_bad_age = bus.retract_verified_residue(self.rid, **self._base_kwargs(max_receipt_age_seconds=0.0))
            self.assertEqual(r_bad_age["detail"], "invalid_max_receipt_age")
            r_bad_tok = bus.retract_verified_residue(self.rid, **self._base_kwargs(claim_token="x"))
            self.assertEqual(r_bad_tok["detail"], "invalid_claim_token")

            # 2) 严禁经 --app 改目标 App 绕过保存路由
            r_app = bus.retract_verified_residue(self.rid, **self._base_kwargs(app_name="Antigravity"))
            self.assertEqual(r_app["detail"], "retract_blocked_app_override_forbidden")

            # 3) CR/LF 绝不做归一化替代原内容比对
            crlf_text = self.full_text.replace("\n", "\r\n", 1)
            r_crlf = bus.retract_verified_residue(
                self.rid,
                **self._base_kwargs(payload_text=crlf_text, expected_full_sha256=_sha256(crlf_text)),
            )
            self.assertEqual(r_crlf["detail"], "payload_prefix_contains_cr")

            # 4) 错误对话 / 错误消息 ID / 改一字前缀
            r_conv = bus.retract_verified_residue(self.rid, **self._base_kwargs(conversation_id="conv-other"))
            self.assertEqual(r_conv["detail"], "retract_blocked_conversation_mismatch")
            r_msg = bus.retract_verified_residue(self.rid, **self._base_kwargs(expected_message_id="msg-other"))
            self.assertEqual(r_msg["detail"], "retract_blocked_message_id_mismatch")
            tampered = self.full_text[:111] + "-" + self.full_text[112:]
            r_edit = bus.retract_verified_residue(
                self.rid,
                **self._base_kwargs(payload_text=tampered, expected_full_sha256=_sha256(tampered)),
            )
            self.assertEqual(r_edit["detail"], "payload_prefix_sha256_mismatch")

            # 5) 过期回执（max_receipt_age_seconds）与失效基线（storeId 漂移）
            self._write_failed_residue_record(updated_at=int(time.time()) - 7200)
            r_exp = bus.retract_verified_residue(self.rid, **self._base_kwargs(max_receipt_age_seconds=60.0))
            self.assertEqual(r_exp["detail"], "retract_blocked_expired_receipt")

            self._write_failed_residue_record(corrupt_store_id="codex:vol:00000000-0000-0000-0000-000000000000:1")
            r_base = bus.retract_verified_residue(self.rid, **self._base_kwargs())
            self.assertTrue(r_base["detail"].startswith("retract_blocked_expired_or_unverifiable_receipt:"))

            # 6) task.json submitObserved=true 或已提交状态均拒
            self._write_failed_residue_record(task_submit_obs=True)
            r_tsub = bus.retract_verified_residue(self.rid, **self._base_kwargs())
            self.assertEqual(r_tsub["detail"], "retract_blocked_already_submitted_or_verified")

            self._write_failed_residue_record(status="woken", submit_obs=True, task_submit_obs=True, verified=True)
            r_woken = bus.retract_verified_residue(self.rid, **self._base_kwargs())
            self.assertEqual(r_woken["detail"], "retract_blocked_not_unsubmitted_residue")

            # 7) 目标原会话已出现真实匹配用户消息 -> 绝对禁止撤回！
            self._write_failed_residue_record()
            _append_jsonl(
                self.rollout,
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": self.full_text}]}},
            )
            r_auth = bus.retract_verified_residue(self.rid, **self._base_kwargs())
            self.assertEqual(r_auth["detail"], "retract_blocked_already_submitted")

        # 重新落回干净历史单并验证正常 dry-run 绝不篡改历史 task.json / receipt.json
        tpath, rpath = self._write_failed_residue_record()
        orig_t = tpath.read_bytes()
        orig_r = rpath.read_bytes()
        gui_cmds: list[list[str]] = []

        def _fake_gui_dry(cmd: list[str], timeout: float = 25.0) -> subprocess.CompletedProcess[str]:
            gui_cmds.append(list(cmd))
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=json.dumps({
                    "ok": True, "action": "retract-residue", "state": "dry_run_ready",
                    "detail": "dry_run_retract_ready", "deleted": False, "verifiedEmpty": False,
                }),
                stderr="",
            )

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=_fake_gui_dry):
            r_dry = bus.retract_verified_residue(self.rid, **self._base_kwargs(dry_run=True))
        self.assertTrue(r_dry["ok"], r_dry)
        self.assertEqual(len(gui_cmds), 1)
        self.assertEqual(gui_cmds[0][1], "retract-residue")
        self.assertIn("--receipt-id", gui_cmds[0])
        self.assertIn("--message-id", gui_cmds[0])
        self.assertIn("--expected-full-sha256", gui_cmds[0])
        self.assertIn("--max-age", gui_cmds[0])
        self.assertIn("--dry-run", gui_cmds[0])
        self.assertEqual(tpath.read_bytes(), orig_t, "历史 task.json 绝不可被修改")
        self.assertEqual(rpath.read_bytes(), orig_r, "历史 receipt.json 绝不可被修改")

    def test_02_receipt_bound_claim_prevents_replay_even_with_new_token_and_unknown_timeout(self) -> None:
        self._write_failed_residue_record()
        payload_file = self.root / "payload.json"
        payload_file.write_text(json.dumps({"text": self.full_text, "sha256": self.full_sha}, ensure_ascii=False), encoding="utf-8")

        canonical_claim = self.syn_home / "retract-claims" / f"{self.rid}.json"
        exec_count = {"n": 0}
        lock = threading.Lock()

        def _fake_atomic_retract(cmd: list[str], timeout: float = 25.0) -> subprocess.CompletedProcess[str]:
            canonical_claim.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                fd = os.open(str(canonical_claim), os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
                os.write(fd, b'{"state":"retracted_verified_empty"}\n')
                os.close(fd)
            except FileExistsError:
                return subprocess.CompletedProcess(
                    cmd, 1,
                    stdout=json.dumps({
                        "ok": False, "state": "aborted_before_delete",
                        "detail": "preflight_retract_already_consumed", "deleted": False, "verifiedEmpty": False,
                    }),
                    stderr="",
                )
            with lock:
                exec_count["n"] += 1
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=json.dumps({
                    "ok": True, "state": "retracted_verified_empty",
                    "detail": "exact_residue_retracted_verified_empty", "deleted": True, "verifiedEmpty": True,
                }),
                stderr="",
            )

        results: list[dict] = []
        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=_fake_atomic_retract):
            def _worker(tok: str) -> None:
                res = cli.main([
                    "retract-residue",
                    "--receipt", self.rid,
                    "--conversation", self.conv_id,
                    "--message-id", self.msg_id,
                    "--target", f"codex:{self.codex_sess}",
                    "--payload-json", str(payload_file),
                    "--full-sha256", self.full_sha,
                    "--residue-sha256", self.res_sha,
                    "--residue-len", "112",
                    "--top-sha256", self.top_sha,
                    "--paragraph-lengths", "94,0,16",
                    "--max-age", "86400",
                    "--claim-token", tok,
                ])
                results.append(res)

            th1 = threading.Thread(target=_worker, args=("R16F-TOKEN-A",))
            th2 = threading.Thread(target=_worker, args=("R16F-TOKEN-B",))
            th1.start(); th2.start()
            th1.join(timeout=10); th2.join(timeout=10)

            # 换第三个新 token 再次调用同一失败单 -> 依然被绑定失败单的规范租约直接拦下！
            r_replay = bus.retract_verified_residue(self.rid, **self._base_kwargs(claim_token="R16F-TOKEN-C"))

        self.assertEqual(exec_count["n"], 1, "并发竞态下即使传入不同 token，同一失败单至多执行 1 次")
        ok_count = sum(1 for r in results if r.get("ok") is True and r.get("deleted") is True)
        blocked_count = sum(1 for r in results if r.get("ok") is False and r.get("detail") == "preflight_retract_already_consumed")
        self.assertEqual((ok_count, blocked_count), (1, 1), results)
        self.assertFalse(r_replay["ok"])
        self.assertEqual(r_replay["detail"], "preflight_retract_already_consumed")

        # 超时或回执不全：绝不能报告为肯定没动过（deleted=None, state=unknown, mutationUncertain=True + 只读复核）
        canonical_claim.unlink()

        def _fake_timeout_then_draft(cmd: list[str], timeout: float = 25.0) -> subprocess.CompletedProcess[str]:
            if cmd[1] == "retract-residue":
                raise subprocess.TimeoutExpired(cmd, timeout)
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"ok": True, "allEmpty": False, "nonEmptyInputs": [{"length": 112}]}), stderr="",
            )

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=_fake_timeout_then_draft):
            r_to = bus.retract_verified_residue(self.rid, **self._base_kwargs(claim_token="R16F-TO"))
        self.assertFalse(r_to["ok"])
        self.assertEqual(r_to["state"], "unknown")
        self.assertIsNone(r_to["deleted"])
        self.assertIsNone(r_to["verifiedEmpty"])
        self.assertTrue(r_to["mutationUncertain"])
        self.assertIn("readOnlyPostInspect", r_to)

        def _fake_truncated_then_draft(cmd: list[str], timeout: float = 25.0) -> subprocess.CompletedProcess[str]:
            if cmd[1] == "retract-residue":
                return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true, "partial":', stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "allEmpty": False}), stderr="")

        with mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"), \
             mock.patch.object(adapters, "_run", side_effect=_fake_truncated_then_draft):
            r_inc = bus.retract_verified_residue(self.rid, **self._base_kwargs(claim_token="R16F-INC"))
        self.assertFalse(r_inc["ok"])
        self.assertEqual(r_inc["state"], "unknown")
        self.assertIsNone(r_inc["deleted"])
        self.assertTrue(r_inc["mutationUncertain"])

    def test_03_compiled_native_retract_cli_enforces_receipt_binding_without_shortcut(self) -> None:
        gui_bin = ROOT / "dist" / "synapse-gui"
        if not gui_bin.is_file():
            self.skipTest("dist/synapse-gui not built")
        env = dict(
            os.environ,
            HOME=str(self.home),
            SYNAPSE_HOME=str(self.syn_home),
            SYNAPSE_GUI_SOCKET=str(self.root / "nonexistent.sock"),
        )
        # 1) 缺证明参数或试图裸清空一律返回非 0 且拒绝执行
        p1 = subprocess.run(
            [str(gui_bin), "retract-residue", "--app", "Finder"],
            capture_output=True, text=True, timeout=10, env=env,
        )
        self.assertNotEqual(p1.returncode, 0)
        self.assertIn("missing_required_retract_proof", p1.stdout)

        # 2) 传齐参数但无真实失败单记录 -> 底层原生入口同样直接拒删（无捷径！）
        base_args = [
            str(gui_bin), "retract-residue",
            "--receipt-id", self.rid,
            "--conversation-id", self.conv_id,
            "--message-id", self.msg_id,
            "--app", "ChatGPT",
            "--session", "agent-synapse",
            "--expected-full-sha256", self.full_sha,
            "--expected-sha256", self.res_sha,
            "--expected-text-len", "112",
            "--expected-top-sha256", self.top_sha,
            "--expected-paragraph-lengths", "94,0,16",
            "--max-age", "86400",
            "--claim-token", "R16F-NATIVE-1",
        ]
        p2 = subprocess.run(base_args, capture_output=True, text=True, timeout=10, env=env)
        self.assertNotEqual(p2.returncode, 0)
        self.assertIn("retract_blocked_missing_receipt_record", p2.stdout)

        # 3) 有失败单但试图通过 --app 改为 Finder -> 底层原生入口同样拒删！
        self._write_failed_residue_record()
        override_args = list(base_args)
        override_args[override_args.index("ChatGPT")] = "Finder"
        p3 = subprocess.run(override_args, capture_output=True, text=True, timeout=10, env=env)
        self.assertNotEqual(p3.returncode, 0)
        self.assertIn("retract_blocked_app_override_forbidden", p3.stdout)


if __name__ == "__main__":
    unittest.main()
