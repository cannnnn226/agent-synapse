"""R17 真实层验证器自测、运行态版本过期检测、历史实收只读归因与防 recoveryCount 刷盘回归测试（全隔离，零桌面操作）。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from synapse import (
    adapters,
    bus,
    cli,
    host_verifier,
    mcp_server,
    protocol,
    receipt as receipt_mod,
    receipt_audit,
    runtime_info,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _valid_bundle(tmp_root: Path) -> dict[str, Any]:
    payload = "【验收测试样本】首段摘要。\n\n1. 明细\n   - 条目甲\n   - 条目乙"
    exp_sha = protocol.digest(receipt_mod.normalize_message_body(payload))
    app_sha = "a" * 64
    proof_path = tmp_root / "submit-proof-att-001.json"
    proof_path.write_text(
        json.dumps(
            {
                "attemptId": "att-001",
                "submitObserved": True,
                "submitDetail": "submit_unconfirmed_skylight_cleared",
                "expectedSha256": exp_sha,
            }
        ),
        encoding="utf-8",
    )
    os.chmod(proof_path, 0o600)
    return {
        "runId": "r17-selftest-01",
        "target": {
            "agent": "codex",
            "session": "00000000-0000-7000-8000-000000000001",
            "app": "ChatGPT",
            "conversationId": "conv-1111222233334444",
            "replyToMessageId": "msg-aaaabbbbccccdddd",
            "idempotencyKey": "r17-selftest-key-1",
        },
        "expectedRuntime": {
            "expectedAppBinarySha256": app_sha,
            "requireFreshResidentMcp": False,
        },
        "observedRuntime": {
            "guiDaemon": {
                "daemonLoadedBinarySha256": app_sha,
                "installedAppSha256": app_sha,
                "daemonStale": False,
                "distMatchesInstalled": True,
            },
            "residentMcpLoadedVersionVerified": True,
            "residentMcpStale": False,
        },
        "preflight": {
            "targetInBackground": True,
            "frontmostBefore": "Antigravity",
            "uniqueTargetWindowCount": 1,
            "draftAllEmpty": True,
            "attachmentsCount": 0,
            "concurrencyIdle": True,
            "baseline": {
                "available": True,
                "agent": "codex",
                "session": "00000000-0000-7000-8000-000000000001",
                "storeId": "codex:ino:1:100",
                "storeFingerprint": {"dev": 1, "ino": 100, "size": 500},
                "baseline": {"rollout": "/tmp/fake.jsonl", "line": 120},
            },
        },
        "deliveryReceipt": {
            "agent": "codex",
            "session": "00000000-0000-7000-8000-000000000001",
            "conversationId": "conv-1111222233334444",
            "replyTo": "msg-aaaabbbbccccdddd",
            "idempotencyKey": "r17-selftest-key-1",
            "deliveryState": "delivered_verified",
            "receiptVerified": True,
            "submitObserved": True,
            "submitProofFile": str(proof_path),
            "payloadText": payload,
            "expectedSha256": exp_sha,
            "expectedLength": len(payload),
            "sendAttemptCount": 1,
        },
        "postcheck": {
            "frontmostAfter": "Antigravity",
            "focusStolen": False,
            "wrongWindowObserved": False,
            "postDraftAllEmpty": True,
            "residueObserved": False,
            "authoritativeScan": {
                "available": True,
                "count": 1,
                "anchors": [125],
                "matchMode": "exact_sha256",
                "matchedSha256": exp_sha,
            },
        },
        "hostCoverage": {
            "codex": {"layer": "real_host_verified", "status": "passed", "app": "ChatGPT", "scope": "反向长文实收"},
            "agy": {"layer": "real_host_verified", "status": "passed", "app": "Antigravity", "scope": "入站与只读核验"},
        },
    }


class TestR17HostVerifierSelfTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="synapse-r17-hv-")
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_01_valid_bundle_passes_and_lists_all_eight_hosts_honestly(self) -> None:
        res = host_verifier.verify_real_host_bundle(_valid_bundle(self.root))
        self.assertTrue(res["ok"])
        self.assertEqual(res["verdict"], "passed")
        self.assertEqual(res["failures"], [])
        self.assertEqual(set(res["hostCoverage"].keys()), set(host_verifier.BUILTIN_HOSTS))
        self.assertEqual(res["hostCoverage"]["claude"]["status"], "not_run")
        self.assertEqual(res["hostCoverage"]["cursor"]["status"], "not_run")

    def test_live_scan_reports_the_unique_anchor_mode_without_promoting_unproven_delivery(self):
        bundle = _valid_bundle(self.root)
        delivery = bundle["deliveryReceipt"]
        delivery.update(submitObserved=False, receiptVerified=False, deliveryState="submitted_unconfirmed")
        mode = "composer_prosemirror_in_turn"
        for anchor_key in (125, "125"):
            scan = {"available": True, "count": 1, "anchors": [125],
                    "expectedSha256": delivery["expectedSha256"],
                    "matchModes": {124: "exact_sha256", anchor_key: mode}}
            with self.subTest(key=anchor_key), mock.patch.object(
                receipt_mod, "find_authoritative_matches", return_value=scan
            ):
                report = host_verifier.verify_real_host_bundle(bundle, verify_live_store=True)
                check = report["checks"]["authoritative_unique_receipt"]
                self.assertTrue(check["ok"])
                self.assertIn("matchMode=" + mode, check["detail"])
                self.assertFalse(report["checks"]["own_submit_proof"]["ok"])
                self.assertFalse(report["ok"])

    def test_02_four_verdicts_not_run_blocked_failed_and_blocked_with_side_effect_fails(self) -> None:
        r_nr = host_verifier.verify_real_host_bundle({"runId": "nr1", "notRun": True, "notRunReason": "skipped_by_flag"})
        self.assertEqual(r_nr["verdict"], "not_run")
        self.assertFalse(r_nr["ok"])

        r_blk = host_verifier.verify_real_host_bundle({"runId": "b1", "blockedReason": "target_frontmost", "writeAttempted": False})
        self.assertEqual(r_blk["verdict"], "blocked")
        self.assertFalse(r_blk["ok"])

        # 阻塞但已发生副作用（抢前台/写尝试/残文）必须降级为 failed
        r_blk_dirty = host_verifier.verify_real_host_bundle({
            "runId": "b2",
            "blockedReason": "target_frontmost",
            "writeAttempted": False,
            "postcheck": {"focusStolen": True},
        })
        self.assertEqual(r_blk_dirty["verdict"], "failed")

    def test_03_all_negative_controls_must_reject(self) -> None:
        # 1) 缺少必需段
        b_miss = _valid_bundle(self.root)
        del b_miss["postcheck"]
        self.assertEqual(host_verifier.verify_real_host_bundle(b_miss)["verdict"], "failed")

        # 2) 串会话
        b_sess = _valid_bundle(self.root)
        b_sess["deliveryReceipt"]["session"] = "wrong-session-uuid"
        r = host_verifier.verify_real_host_bundle(b_sess)
        self.assertEqual(r["verdict"], "failed")
        self.assertFalse(r["checks"]["target_session_binding"]["ok"])

        # 3) 仅返回码成功 / 仅输入框清空（无权威存储实收命中）绝不报通过
        b_cleared_only = _valid_bundle(self.root)
        b_cleared_only["postcheck"]["authoritativeScan"] = {"available": True, "count": 0, "anchors": []}
        r = host_verifier.verify_real_host_bundle(b_cleared_only)
        self.assertEqual(r["verdict"], "failed")
        self.assertFalse(r["checks"]["authoritative_unique_receipt"]["ok"])

        # 4) 缺少本方 0600 提交证明（即使权威存储有 1 条同文也不得认领）
        b_no_proof = _valid_bundle(self.root)
        b_no_proof["deliveryReceipt"]["submitProofFile"] = str(self.root / "nonexistent-proof.json")
        r = host_verifier.verify_real_host_bundle(b_no_proof)
        self.assertEqual(r["verdict"], "failed")
        self.assertFalse(r["checks"]["own_submit_proof"]["ok"])

        # 5) 重复投递（count == 2）
        b_dup = _valid_bundle(self.root)
        b_dup["postcheck"]["authoritativeScan"]["count"] = 2
        b_dup["postcheck"]["authoritativeScan"]["anchors"] = [125, 128]
        r = host_verifier.verify_real_host_bundle(b_dup)
        self.assertEqual(r["verdict"], "failed")
        self.assertIn("duplicate_delivery", r["checks"]["authoritative_unique_receipt"]["detail"])

        # 6) 旧数据（命中锚点 <= 基线位置 120）
        b_old = _valid_bundle(self.root)
        b_old["postcheck"]["authoritativeScan"]["anchors"] = [118]
        r = host_verifier.verify_real_host_bundle(b_old)
        self.assertEqual(r["verdict"], "failed")
        self.assertIn("stale_pre_baseline", r["checks"]["authoritative_unique_receipt"]["detail"])

        # 7) 存储指纹漂移（receipt_store_changed）
        b_drift = _valid_bundle(self.root)
        b_drift["postcheck"]["authoritativeScan"] = {"available": False, "count": 0, "reason": "receipt_store_changed"}
        r = host_verifier.verify_real_host_bundle(b_drift)
        self.assertEqual(r["verdict"], "failed")

        # 8) 发后残文
        b_res = _valid_bundle(self.root)
        b_res["postcheck"]["residueObserved"] = True
        b_res["postcheck"]["postDraftAllEmpty"] = False
        r = host_verifier.verify_real_host_bundle(b_res)
        self.assertEqual(r["verdict"], "failed")
        self.assertFalse(r["checks"]["zero_post_send_residue"]["ok"])

        # 9) 抢前台或串窗
        b_fg = _valid_bundle(self.root)
        b_fg["postcheck"]["frontmostAfter"] = "ChatGPT"
        r = host_verifier.verify_real_host_bundle(b_fg)
        self.assertEqual(r["verdict"], "failed")
        self.assertFalse(r["checks"]["no_focus_steal_no_wrong_window"]["ok"])

        # 10) 运行态守护进程版本过期/不匹配
        b_stale = _valid_bundle(self.root)
        b_stale["observedRuntime"]["guiDaemon"]["daemonStale"] = True
        r = host_verifier.verify_real_host_bundle(b_stale)
        self.assertEqual(r["verdict"], "failed")
        self.assertFalse(r["checks"]["runtime_gui_version"]["ok"])

        # 11-18) 严格证据完整性反例（杜绝缺锚点、锚点与计数矛盾、缺正文哈希、负计数、0 次提交、缺基线位置、缺附件状态、缺前台/串窗证据蒙混通过）
        adversarial_mutations = [
            ("missing_anchors", lambda b: b["postcheck"]["authoritativeScan"].pop("anchors")),
            ("empty_anchors", lambda b: b["postcheck"]["authoritativeScan"].__setitem__("anchors", [])),
            ("two_anchors_count_1", lambda b: b["postcheck"]["authoritativeScan"].__setitem__("anchors", [125, 128])),
            ("missing_matched_sha", lambda b: b["postcheck"]["authoritativeScan"].pop("matchedSha256")),
            ("negative_count", lambda b: b["postcheck"]["authoritativeScan"].__setitem__("count", -1)),
            ("zero_attempts", lambda b: b["deliveryReceipt"].__setitem__("sendAttemptCount", 0)),
            ("missing_attempts", lambda b: b["deliveryReceipt"].pop("sendAttemptCount")),
            ("missing_baseline_pos", lambda b: b["preflight"]["baseline"]["baseline"].pop("line")),
            ("missing_attachments_count", lambda b: b["preflight"].pop("attachmentsCount")),
            ("missing_frontmost_after", lambda b: b["postcheck"].pop("frontmostAfter")),
            ("missing_focus_stolen", lambda b: b["postcheck"].pop("focusStolen")),
            ("missing_wrong_window", lambda b: b["postcheck"].pop("wrongWindowObserved")),
            ("missing_residue_flag", lambda b: b["postcheck"].pop("residueObserved")),
        ]
        for label, mutate in adversarial_mutations:
            with self.subTest(adversarial=label):
                bad = _valid_bundle(self.root)
                mutate(bad)
                res_bad = host_verifier.verify_real_host_bundle(bad)
                self.assertEqual(res_bad["verdict"], "failed", f"{label} must fail: {res_bad}")
                self.assertFalse(res_bad["ok"])

    def test_04_cli_verify_real_host_exit_codes_and_report_writing(self) -> None:
        script = REPO_ROOT / "scripts" / "verify_real_host.py"
        for name, payload, exp_rc in (
            ("pass", _valid_bundle(self.root), 0),
            ("fail", {"runId": "f1"}, 1),
            ("block", {"runId": "b1", "blockedReason": "draft_present", "writeAttempted": False}, 2),
            ("notrun", {"runId": "n1", "notRun": True}, 3),
        ):
            bf = self.root / f"{name}.json"
            rf = self.root / f"{name}-report.json"
            bf.write_text(json.dumps(payload), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", str(script), "--bundle", str(bf), "--report", str(rf)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, exp_rc, f"{name}: stderr={proc.stderr} stdout={proc.stdout}")
            self.assertTrue(rf.is_file())
            rep = json.loads(rf.read_text(encoding="utf-8"))
            self.assertTrue(rep["readOnly"])


class TestR17RuntimeIntrospectionAndStaleDetection(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="synapse-r17-rt-")
        self.root = Path(self.tmp.name)
        self.syn_home = self.root / "syn-home"
        self.syn_home.mkdir(mode=0o700, parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_01_live_isolated_mcp_subprocess_registers_0600_fingerprint_and_detects_disk_upgrade_and_legacy_honesty(self) -> None:
        # 复制精简源码包到隔离目录以便安全修改磁盘模块验证过期检测（绝不改动真实仓库源码）
        pkg_copy = self.root / "copy_repo" / "synapse"
        shutil.copytree(REPO_ROOT / "synapse", pkg_copy, ignore=shutil.ignore_patterns("__pycache__"))

        env = os.environ.copy()
        env.update(
            {
                "HOME": str(self.root),
                "SYNAPSE_HOME": str(self.syn_home),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
                "SYNAPSE_DISABLE_AUTO_RECOVERY": "1",
                # 保留 R17 对关闭自动更新时的旧版检测与退出清理验证。开启路径由 R18 对照。
                "SYNAPSE_DISABLE_MCP_AUTO_REFRESH": "1",
                "SYNAPSE_GUI_BIN": "/usr/bin/false",
                "PYTHONPATH": str(self.root / "copy_repo"),
            }
        )
        proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "synapse.cli", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self.root / "copy_repo"),
            env=env,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            reg_file = self.syn_home / "runtime" / f"mcp-{proc.pid}.json"
            for _ in range(60):
                if reg_file.is_file():
                    break
                time.sleep(0.05)
            self.assertTrue(reg_file.is_file(), "MCP 子进程启动后未落盘运行态自省文件")
            self.assertEqual(os.stat(reg_file).st_mode & 0o777, 0o600)

            # 经 MCP 协议直接调用 synapse_agents，验证内含 runtime 自省字段且初始未过期
            req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "synapse_agents", "arguments": {}}}) + "\n"
            proc.stdin.write(req.encode("utf-8"))
            proc.stdin.flush()
            raw_line = proc.stdout.readline().decode("utf-8")
            resp = json.loads(raw_line)
            data = json.loads(resp["result"]["content"][0]["text"])
            self.assertIn("runtime", data)
            self.assertTrue(data["runtime"]["currentProcess"]["loadedVersionVerified"])
            self.assertFalse(data["runtime"]["currentProcess"]["stale"])
            self.assertFalse(data["runtime"]["hotReloadSupported"])
            self.assertFalse(data["runtime"]["workerRotationSupported"])

            # 模拟代码升级：修改磁盘上 copy_repo/synapse/protocol.py（进程内存仍停留在旧版本）
            proto_copy = pkg_copy / "protocol.py"
            proto_copy.write_text(proto_copy.read_text(encoding="utf-8") + "\n# r17 simulated upgrade\n", encoding="utf-8")

            # 再向同一常驻 MCP 发送一次 synapse_agents -> 必须精确检测出 stale=True 且点名 synapse/protocol.py！
            req2 = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "synapse_agents", "arguments": {}}}) + "\n"
            proc.stdin.write(req2.encode("utf-8"))
            proc.stdin.flush()
            resp2 = json.loads(proc.stdout.readline().decode("utf-8"))
            data2 = json.loads(resp2["result"]["content"][0]["text"])
            rt2 = data2["runtime"]
            self.assertTrue(rt2["currentProcess"]["stale"])
            self.assertIn("synapse/protocol.py", rt2["currentProcess"]["staleModules"])
            self.assertEqual(rt2["refreshSafety"], "idle_host_reconnect_recommended")

            # 模拟存在进行中任务 + 混用未接入自省的旧常驻进程 -> 严禁中断 & 如实标 legacy_uninstrumented
            active_dir = self.syn_home / "dispatches" / "task-active-01"
            active_dir.mkdir(parents=True)
            (active_dir / "task.json").write_text(json.dumps({"task": "task-active-01", "status": "watching"}), encoding="utf-8")

            fake_procs = [
                {"pid": proc.pid, "ppid": os.getpid(), "hostHint": "antigravity", "startedAt": int(time.time()) - 10},
                {"pid": 999991, "ppid": 1, "hostHint": "chatgpt_codex", "startedAt": int(time.time()) - 3600, "startedAtText": "Fri Jan  1 20:49:29 2027"},
            ]
            health = runtime_info.inspect_runtime_health(
                include_gui=False,
                synapse_home=self.syn_home,
                package_dir=pkg_copy,
                code_root=self.root / "copy_repo",
                os_processes=fake_procs,
            )
            self.assertTrue(health["mixedVersionDetected"])
            self.assertEqual(health["activeInFlightTasks"], 1)
            self.assertEqual(health["refreshSafety"], "busy_do_not_interrupt")
            legacy = next(r for r in health["residentMcpProcesses"] if r["pid"] == 999991)
            self.assertEqual(legacy["introspectionStatus"], "legacy_uninstrumented")
            self.assertFalse(legacy["loadedVersionVerified"])
            self.assertIsNone(legacy["stale"])
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
        # 退出后自动清理注册文件
        self.assertFalse((self.syn_home / "runtime" / f"mcp-{proc.pid}.json").exists())


class TestR17ReceiptAuditAndAntiChurn(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="synapse-r17-audit-")
        self.root = Path(self.tmp.name)
        self.syn_home = self.root / "synapse"
        self.agy_brain = self.root / "agy-brain"
        self.codex_home = self.root / "codex-home"
        for d in (self.syn_home, self.agy_brain, self.codex_home):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(self.syn_home, 0o700)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.root),
                "SYNAPSE_HOME": str(self.syn_home),
                "AGY_BRAIN_DIR": str(self.agy_brain),
                "CODEX_HOME": str(self.codex_home),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def _make_agy_transcript(self, sess: str, rows: list[dict[str, Any]]) -> Path:
        p = self.agy_brain / sess / ".system_generated" / "logs" / "transcript_full.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        return p

    def test_01_readonly_historical_attribution_distinguishes_all_categories_and_mutates_zero_files(self) -> None:
        sess = "sess-agy-audit-01"
        msg_verifiable = "verifiable-body-unique-001"
        msg_unproven_same = "unproven-same-text-002"
        msg_shared_dup = "shared-dup-body-003"
        tpath = self._make_agy_transcript(
            sess,
            [
                {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\ninit\n</USER_REQUEST>"},
            ],
        )
        trusted_base = receipt_mod.capture_session_baseline("agy", sess, adapters)
        assert trusted_base and trusted_base.get("available")
        with tpath.open("a", encoding="utf-8") as fh:
            for row in (
                {"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": f"<USER_REQUEST>\n{msg_verifiable}\n</USER_REQUEST>"},
                {"step_index": 3, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": f"<USER_REQUEST>\n{msg_unproven_same}\n</USER_REQUEST>"},
                {"step_index": 4, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": f"<USER_REQUEST>\n{msg_shared_dup}\n</USER_REQUEST>"},
            ):
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        st = tpath.stat()
        pre_reboot_base = {
            "available": True,
            "agent": "agy",
            "session": sess,
            "storeId": f"agy:ino:{st.st_dev + 99}:{st.st_ino}",
            "baseline": {"transcript": str(tpath), "step": 1},
        }

        def write_rec(rid: str, task_obj: dict[str, Any], receipt_obj: dict[str, Any] | None = None, proof: dict[str, Any] | None = None) -> None:
            d = self.syn_home / "dispatches" / rid
            d.mkdir(parents=True, exist_ok=True)
            (d / "task.json").write_text(json.dumps(task_obj, ensure_ascii=False), encoding="utf-8")
            if receipt_obj is not None:
                (d / "receipt.json").write_text(json.dumps(receipt_obj, ensure_ascii=False), encoding="utf-8")
            if proof is not None:
                pf = d / "submit-proof-att-001.json"
                pf.write_text(json.dumps(proof, ensure_ascii=False), encoding="utf-8")
                os.chmod(pf, 0o600)

        sha_v = protocol.digest(receipt_mod.normalize_message_body(msg_verifiable))
        sha_u = protocol.digest(receipt_mod.normalize_message_body(msg_unproven_same))
        sha_d = protocol.digest(receipt_mod.normalize_message_body(msg_shared_dup))
        sha_none = protocol.digest("never-written-body")

        # 1) 可只读证实（有效 0600 proof + 可信基线 + 唯一匹配），绝不补签
        write_rec(
            "send-100000000001",
            {"task": "send-100000000001", "status": "unknown", "deliveryState": "submitted_unconfirmed", "targetAgent": "agy", "targetSession": sess, "expectedSha256": sha_v, "submitObserved": True, "receiptBaseline": trusted_base},
            {"agent": "agy", "session": sess, "expectedSha256": sha_v, "submitObserved": True, "receiptBaseline": trusted_base},
            {"attemptId": "att-001", "submitObserved": True, "expectedSha256": sha_v, "submitDetail": "submit_unconfirmed_skylight_cleared"},
        )
        # 2) 明确未提交（残文中止 + submitObserved=False + 零命中）
        write_rec(
            "send-100000000002",
            {"task": "send-100000000002", "status": "unsubmitted_residue", "deliveryState": "unsubmitted_residue", "targetAgent": "agy", "targetSession": sess, "expectedSha256": sha_none, "submitObserved": False, "receiptBaseline": trusted_base},
        )
        # 3) 证据不足：目标转录里出现同文，但无本方 proof 且跨重启 storeId 漂移 -> 严禁按同文认领
        write_rec(
            "task-pre-reboot-03",
            {"task": "task-pre-reboot-03", "status": "unknown", "deliveryState": "submitted_unconfirmed", "targetAgent": "agy", "targetSession": sess, "expectedSha256": sha_u, "submitObserved": False, "receiptBaseline": pre_reboot_base},
        )
        # 4) 两条记录共享同一 expectedSha256 -> 即使有 proof 也不得归属到单一记录
        for rid in ("send-100000000004", "send-100000000005"):
            write_rec(
                rid,
                {"task": rid, "status": "unknown", "deliveryState": "submitted_unconfirmed", "targetAgent": "agy", "targetSession": sess, "expectedSha256": sha_d, "submitObserved": True, "receiptBaseline": trusted_base},
                proof={"attemptId": "att-001", "submitObserved": True, "expectedSha256": sha_d},
            )

        conv_dir = self.syn_home / "conversations"
        conv_dir.mkdir(parents=True, exist_ok=True)
        (conv_dir / "conv-r17audit00000001.json").write_text(
            json.dumps(
                {
                    "conversationId": "conv-r17audit00000001",
                    "messages": [
                        {"messageId": f"msg-{i}", "taskId": rid, "kind": "one_way"}
                        for i, rid in enumerate(
                            ["send-100000000001", "send-100000000002", "task-pre-reboot-03", "send-100000000004", "send-100000000005", "send-missing-disk"]
                        )
                    ],
                }
            ),
            encoding="utf-8",
        )

        # 审计前记录全目录文件快照，验证审计 100% 零写盘
        before_snap = {str(p): _sha256(p.read_text(encoding="utf-8")) for p in sorted(self.syn_home.rglob("*.json"))}
        out = cli.main(["audit-receipts", "--conversation", "conv-r17audit00000001"])
        after_snap = {str(p): _sha256(p.read_text(encoding="utf-8")) for p in sorted(self.syn_home.rglob("*.json"))}
        self.assertEqual(before_snap, after_snap, "audit-receipts 绝不允许改写磁盘记录")

        self.assertTrue(out["ok"])
        self.assertTrue(out["readOnly"])
        by_id = {r["recordId"]: r for r in out["records"]}
        self.assertEqual(by_id["send-100000000001"]["deliveryAttribution"], "verifiable_delivered_readonly")
        self.assertFalse(by_id["send-100000000001"]["canBackSign"])
        self.assertEqual(by_id["send-100000000002"]["deliveryAttribution"], "confirmed_unsubmitted")
        self.assertEqual(by_id["task-pre-reboot-03"]["deliveryAttribution"], "insufficient_evidence_unverifiable")
        self.assertEqual(by_id["task-pre-reboot-03"]["evidence"]["diagnosticRawPostPositionScan"]["shaHits"], [3])
        self.assertEqual(by_id["send-100000000004"]["deliveryAttribution"], "insufficient_evidence_unverifiable")
        self.assertEqual(by_id["send-100000000005"]["deliveryAttribution"], "insufficient_evidence_unverifiable")
        self.assertEqual(by_id["send-missing-disk"]["deliveryAttribution"], "insufficient_evidence_unverifiable")

    def test_02_unproven_manual_required_recovery_is_idempotent_no_recovery_count_churn(self) -> None:
        sess = "sess-agy-churn-01"
        wake_body = "wake-message-should-never-claim"
        tpath = self._make_agy_transcript(
            sess,
            [
                {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\ninit\n</USER_REQUEST>"},
            ],
        )
        trusted_base = receipt_mod.capture_session_baseline("agy", sess, adapters)
        assert trusted_base and trusted_base.get("available")
        with tpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": f"<USER_REQUEST>\n{wake_body}\n</USER_REQUEST>"}) + "\n")
        tid = "a" * 32
        tdir = self.syn_home / "dispatches" / tid
        tdir.mkdir(parents=True, mode=0o700)
        os.chmod(self.syn_home / "dispatches", 0o700)
        os.chmod(tdir, 0o700)
        task_init = {
            "protocol": "agent-synapse-v1",
            "task": tid,
            "callerAgent": "agy",
            "callerSession": sess,
            "targetAgent": "codex",
            "targetSession": "00000000-0000-7000-8000-000000000001",
            "status": "unknown",
            "event": "stop",
            "deliveryState": "submitted_unconfirmed",
            "deliveryPhase": "unconfirmed",
            "receiptVerified": False,
            "submitObserved": False,
            "autoResendAllowed": False,
            "lastWakeMessage": wake_body,
            "receiptBaseline": trusted_base,
            "recoveryCount": 0,
        }
        tf = tdir / "task.json"
        tf.write_text(json.dumps(task_init), encoding="utf-8")
        os.chmod(tf, 0o600)

        # 第一次恢复进入 manual_required，recoveryCount -> 1，绝不认领目标中已有的同文
        bus.recover_tasks(source="test_r17_first")
        after1 = json.loads((tdir / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(after1["recoveryState"], "manual_required")
        self.assertEqual(after1["receiptDetail"], "unproven_submit_cannot_claim_external_match")
        self.assertFalse(after1["receiptVerified"])
        self.assertEqual(after1["recoveryCount"], 1)

        # 连续再跑 3 轮定时恢复：必须幂等停在 recoveryCount == 1，不再反复改写磁盘
        for i in range(3):
            bus.recover_tasks(source=f"test_r17_tick_{i}")
        after2 = json.loads((tdir / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(after2["recoveryCount"], 1)
        self.assertFalse(after2["receiptVerified"])


if __name__ == "__main__":
    unittest.main()
