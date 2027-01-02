"""R13 冷启动回执严格校验独立回归套件（隔离临时 HOME/SYNAPSE_HOME，零真实宿主操作、零切窗、零剪贴板改动）。

覆盖：
1. incomplete（缺失 activationObserved / focusStolen / 两者均缺失 / 非对称前后前台）：
   严格禁切窗（noFlash=True）下 0 次二次 bg-send、autoResendAllowed=False、submitObserved=False、receiptVerified=False，
   明确区分“未能核实焦点状态”（cold_start_failed:focus_evidence_unverified, focusStolen=None）与“确实抢焦”（cold_start_focus_stolen_no_flash, focusStolen=True）。
2. 非布尔值（0 / 1 / "false" / "true" / "" / None / [] / {}）及非字符串 frontmost 字段：全部严格拦截，0 写入、0 自动重试。
3. 信息矛盾：
   - 焦点夺取矛盾（focusStolen=False + activationObserved=True、focusStolen=True + activationObserved=False、
     frontmostBefore="ChatGPT" -> frontmostAfter="Antigravity"/bundleId/大小写变体、detail 含 focus_stolen、失败或预检返回中夹带夺焦）：
     统一归类为“确实抢焦”拦截（cold_start_focus_stolen_no_flash, focusStolen=True, autoResendAllowed=False）。
   - 启动证明/元数据矛盾（新冷启声称启动前即在前台、launched & alreadyRunning 同为 True、非布尔 launched、pid=True、
     ok=True 且 windowCount=0、action 错配、rc 与 ok 矛盾、ok=True 搭配失败 detail、preflight 搭配 launched=True）：
     全部拦截，0 写入、0 自动重试。
4. 正例与既有语义保护：
   - 严格热态唯一实收（0 次 launch-app）；
   - 严格布尔 focusStolen=False & activationObserved=False 的非风险宿主冷启动成功并写入 1 次（含用户自行切到无关 App 场景）；
   - preflight_cold_start_focus_risk_no_flash 拉起前安全退避；
   - 非严格模式（noFlash=False）保留既有冷启动能力；
   - 落盘任务遇到 cold_start_failed:focus_evidence_unverified 时 wake_retry 不自动重发、不篡改状态且不误认领外部同文。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from synapse import adapters, bus, config as cfg_mod, mcp_server


def _write_agy_transcript(brain_dir: Path, session_id: str, rows: list[dict[str, Any]]) -> Path:
    tpath = brain_dir / session_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    with tpath.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return tpath


def _append_agy_row(tpath: Path, row: dict[str, Any]) -> None:
    with tpath.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


class TestR13ColdStartReceiptValidation(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="synapse-r13-coldstart-")
        self.root = Path(self._td.name)
        self.fake_home = self.root / "home"
        self.fake_home.mkdir(mode=0o700, parents=True)
        self.syn_home = self.fake_home / ".agent-synapse"
        self.syn_home.mkdir(mode=0o700, parents=True)
        self.brain = self.root / "agy-brain"
        self.codex_home = self.root / "codex-home"
        self.codex_home.mkdir(parents=True)
        self.zcode_db = self.root / "zcode" / "db.sqlite"
        self.zcode_db.parent.mkdir(parents=True)
        self.notify_sink = self.root / "notify-sink.jsonl"

        self.caller_session = "019f0001-0000-7000-8000-000000000d53"
        self.caller_spec = f"codex:{self.caller_session}"
        self.target_session = "ee000002-0000-4000-8000-000000000336"
        self.target_spec = f"agy:{self.target_session}"

        rollout = self.codex_home / "sessions" / f"rollout-{self.caller_session}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": self.caller_session}}) + "\n",
            encoding="utf-8",
        )
        db = sqlite3.connect(self.codex_home / "state_5.sqlite")
        db.execute("create table if not exists threads (id text primary key, rollout_path text)")
        db.execute("insert or replace into threads values (?, ?)", (self.caller_session, str(rollout)))
        db.commit()
        db.close()
        (self.codex_home / "session_index.jsonl").write_text(
            json.dumps({"id": self.caller_session, "thread_name": "CodexCallerSession"}) + "\n",
            encoding="utf-8",
        )

        self._step_seq = 10
        self.tpath = _write_agy_transcript(
            self.brain,
            self.target_session,
            [
                {
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "status": "DONE",
                    "content": "<USER_REQUEST>\ninit\n</USER_REQUEST>",
                },
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "status": "DONE",
                    "content": "ready",
                },
            ],
        )

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.fake_home),
                "SYNAPSE_HOME": str(self.syn_home),
                "AGY_BRAIN_DIR": str(self.brain),
                "CODEX_HOME": str(self.codex_home),
                "ZCODE_DB_PATH": str(self.zcode_db),
                "SYNAPSE_DISABLE_LAUNCHCTL": "1",
                "SYNAPSE_SETTLE_SECONDS": "0.04",
                "SYNAPSE_RECEIPT_TIMEOUT": "0.12",
                "SYNAPSE_NOTIFICATION_SINK": str(self.notify_sink),
                "OPENCODE_CONFIG": "",
                "CODEX_THREAD_ID": "",
                "ANTIGRAVITY_CONVERSATION_ID": "",
                "ZCODE_SESSION_ID": "",
                "CLAUDE_SESSION_ID": "",
            },
            clear=False,
        )
        self._env_patch.start()

        cfg = cfg_mod.default_config()
        cfg["agentWakeModes"]["codex"] = "app"
        cfg["agentWakeModes"]["agy"] = "app"
        cfg["agentApps"]["codex"] = "ChatGPT"
        cfg["agentApps"]["agy"] = "Antigravity"
        cfg_mod.save_config(cfg)

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._td.cleanup()

    def _base_launch_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "action": "launch-app",
            "app": "Antigravity",
            "pid": 97018,
            "launched": True,
            "alreadyRunning": False,
            "windowCount": 1,
            "composerReady": True,
            "frontmostBefore": "ChatGPT",
            "frontmostAfter": "ChatGPT",
            "focusStolen": False,
            "activationObserved": False,
            "expectedBundleId": "com.google.antigravity",
            "observedBundleId": "com.google.antigravity",
            "elapsedMs": 1120,
            "detail": "launched_composer_ready",
        }

    def _run_send(
        self,
        launch_payload: dict[str, Any],
        *,
        launch_rc: int = 0,
        no_flash: bool = True,
        launch_if_closed: bool = True,
        hot: bool = False,
        text_tag: str = "case",
        via_mcp: bool = True,
        app_name: str = "Antigravity",
    ) -> tuple[dict[str, Any], list[str], list[str]]:
        calls: list[str] = []
        written: list[str] = []

        def fake_run(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
            verb = cmd[1]
            calls.append(verb)
            if verb == "bg-send":
                if not hot and "--pid" not in cmd:
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout=json.dumps({"ok": False, "action": "bg-send", "app": app_name, "detail": "app_not_running"}),
                        stderr="",
                    )
                body = cmd[cmd.index("--text") + 1]
                written.append(body)
                self._step_seq += 1
                _append_agy_row(
                    self.tpath,
                    {
                        "step_index": self._step_seq,
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "status": "DONE",
                        "content": f"<USER_REQUEST>\n{body}\n</USER_REQUEST>",
                    },
                )
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout=json.dumps({
                        "ok": False,
                        "action": "bg-send",
                        "detail": "submit_unconfirmed_skylight_cleared",
                        "pid": 97018,
                        "app": app_name,
                    }),
                    stderr="",
                )
            if verb == "launch-app":
                return subprocess.CompletedProcess(
                    cmd,
                    launch_rc,
                    stdout=json.dumps(launch_payload),
                    stderr="",
                )
            raise AssertionError(f"unexpected verb: {cmd}")

        with (
            mock.patch.object(adapters, "find_gui_bin", return_value="/fake/synapse-gui"),
            mock.patch.object(adapters, "_run", side_effect=fake_run),
            mock.patch.object(adapters, "_resolve_caller_session_title", return_value="AgentSynapse"),
            mock.patch.object(adapters, "send_macos_notification", return_value=False),
            mock.patch("subprocess.Popen", side_effect=AssertionError("external command denied")),
        ):
            if via_mcp:
                res = mcp_server.dispatch_tool(
                    "synapse_send",
                    {
                        "to": self.target_spec,
                        "from": self.caller_spec,
                        "mode": "app",
                        "app": app_name,
                        "noFlash": no_flash,
                        "launchIfClosed": launch_if_closed,
                        "text": f"r13-{text_tag}",
                    },
                )
            else:
                res = bus.send_message(
                    self.target_spec,
                    f"r13-{text_tag}",
                    caller_spec=self.caller_spec,
                    mode="app",
                    app_name=app_name,
                    no_flash=no_flash,
                    launch_if_closed=launch_if_closed,
                )
        return res, calls, written

    def test_r13_incomplete_focus_fields_blocked_and_distinguished_from_focus_stolen(self) -> None:
        """缺失 activationObserved / focusStolen / 两者均缺失 / 非对称前台快照：0 次二次 bg-send、禁自动重发，归类为未能核实而非确实抢焦。"""
        variants: list[tuple[str, list[str]]] = [
            ("missing_activation_observed", ["activationObserved"]),
            ("missing_focus_stolen", ["focusStolen"]),
            ("missing_both_focus_fields", ["focusStolen", "activationObserved"]),
            ("missing_frontmost_after", ["frontmostAfter"]),
            ("missing_frontmost_before", ["frontmostBefore"]),
        ]
        for label, drop_keys in variants:
            with self.subTest(case=label):
                payload = self._base_launch_payload()
                for k in drop_keys:
                    payload.pop(k, None)
                res, calls, written = self._run_send(payload, no_flash=True, text_tag=label)
                self.assertEqual(calls, ["bg-send", "launch-app"], (label, calls))
                self.assertEqual(written, [], label)
                self.assertEqual(res["status"], "deferred_no_flash", (label, res))
                self.assertEqual(res["deliveryState"], "deferred", (label, res))
                self.assertEqual(res["detail"], "cold_start_failed:focus_evidence_unverified", (label, res))
                self.assertEqual(res["receiptDetail"], "cold_start_failed:focus_evidence_unverified", (label, res))
                self.assertNotIn("focus_stolen", str(res["receiptDetail"]))
                self.assertIsNone(res.get("focusStolen"), (label, res))
                self.assertFalse(res["autoResendAllowed"], (label, res))
                self.assertFalse(res["submitObserved"], (label, res))
                self.assertFalse(res["receiptVerified"], (label, res))

    def test_r13_non_bool_focus_and_activation_values_blocked(self) -> None:
        """focusStolen / activationObserved 为非布尔值（0/1/"false"/"true"/""/None/[]/{}）及非字符串前台字段：全部拦截为未核实，0 写入、0 重试。"""
        non_bool_values: list[Any] = [0, 1, "false", "true", "", None, [], {}]
        for field in ("focusStolen", "activationObserved"):
            for bad_val in non_bool_values:
                label = f"{field}_{type(bad_val).__name__}_{bad_val!r}"
                with self.subTest(case=label):
                    payload = self._base_launch_payload()
                    payload[field] = bad_val
                    res, calls, written = self._run_send(payload, no_flash=True, text_tag=label)
                    self.assertEqual(calls, ["bg-send", "launch-app"], (label, calls))
                    self.assertEqual(written, [], label)
                    self.assertEqual(res["status"], "deferred_no_flash", (label, res))
                    self.assertEqual(res["deliveryState"], "deferred", (label, res))
                    self.assertEqual(res["detail"], "cold_start_failed:focus_evidence_unverified", (label, res))
                    self.assertEqual(res["receiptDetail"], "cold_start_failed:focus_evidence_unverified", (label, res))
                    self.assertIsNone(res.get("focusStolen"), (label, res))
                    self.assertFalse(res["autoResendAllowed"], (label, res))
                    self.assertFalse(res["submitObserved"], (label, res))
                    self.assertFalse(res["receiptVerified"], (label, res))

        # 两个字段同时给非布尔假值也必须拦截
        both_bad = self._base_launch_payload()
        both_bad.update(focusStolen=0, activationObserved="false")
        res_both, calls_both, written_both = self._run_send(both_bad, no_flash=True, text_tag="both_non_bool")
        self.assertEqual(calls_both, ["bg-send", "launch-app"])
        self.assertEqual(written_both, [])
        self.assertEqual(res_both["receiptDetail"], "cold_start_failed:focus_evidence_unverified")
        self.assertIsNone(res_both.get("focusStolen"))
        self.assertFalse(res_both["autoResendAllowed"])

        # frontmostBefore / frontmostAfter 为非字符串（None / 数值 / 布尔 / 列表）同样归为未能核实
        for fm_field in ("frontmostBefore", "frontmostAfter"):
            for bad_fm in (None, 123, False, ["ChatGPT"]):
                label = f"{fm_field}_{type(bad_fm).__name__}"
                with self.subTest(case=label):
                    payload = self._base_launch_payload()
                    payload[fm_field] = bad_fm
                    res, calls, written = self._run_send(payload, no_flash=True, text_tag=label)
                    self.assertEqual(calls, ["bg-send", "launch-app"])
                    self.assertEqual(written, [])
                    self.assertEqual(res["receiptDetail"], "cold_start_failed:focus_evidence_unverified")
                    self.assertIsNone(res.get("focusStolen"))
                    self.assertFalse(res["autoResendAllowed"])

    def test_r13_contradictory_focus_steal_evidence_classified_as_focus_stolen(self) -> None:
        """布尔字段、detail 或前后前台矛盾表明确已抢焦：统一走 cold_start_focus_stolen_no_flash，focusStolen=True，0 写入、0 自动重试。"""
        steal_cases: list[tuple[str, dict[str, Any], int]] = [
            ("false_focus_true_activation", {"focusStolen": False, "activationObserved": True}, 0),
            ("true_focus_false_activation", {"focusStolen": True, "activationObserved": False}, 0),
            ("both_true", {"focusStolen": True, "activationObserved": True}, 0),
            (
                "frontmost_switched_to_target",
                {"focusStolen": False, "activationObserved": False, "frontmostBefore": "ChatGPT", "frontmostAfter": "Antigravity"},
                0,
            ),
            (
                "frontmost_switched_to_target_case_insensitive",
                {"focusStolen": False, "activationObserved": False, "frontmostBefore": "ChatGPT", "frontmostAfter": "antigravity"},
                0,
            ),
            (
                "frontmost_empty_before_target_after",
                {"focusStolen": False, "activationObserved": False, "frontmostBefore": "", "frontmostAfter": "Antigravity"},
                0,
            ),
            (
                "frontmost_target_bundle_id_after",
                {"focusStolen": False, "activationObserved": False, "frontmostBefore": "ChatGPT", "frontmostAfter": "com.google.antigravity"},
                0,
            ),
            (
                "detail_contradicts_false_flags",
                {"focusStolen": False, "activationObserved": False, "detail": "launch_focus_stolen_no_flash"},
                0,
            ),
            (
                "failed_launch_with_frontmost_steal",
                {
                    "ok": False,
                    "composerReady": False,
                    "focusStolen": False,
                    "activationObserved": False,
                    "frontmostBefore": "ChatGPT",
                    "frontmostAfter": "Antigravity",
                    "detail": "launch_composer_timeout:no_composer_found",
                },
                1,
            ),
            (
                "preflight_detail_contradicted_by_frontmost_steal",
                {
                    "ok": False,
                    "launched": False,
                    "composerReady": False,
                    "focusStolen": False,
                    "activationObserved": False,
                    "frontmostBefore": "ChatGPT",
                    "frontmostAfter": "Antigravity",
                    "detail": "preflight_cold_start_focus_risk_no_flash",
                },
                1,
            ),
        ]
        for label, overrides, rc in steal_cases:
            with self.subTest(case=label):
                payload = self._base_launch_payload()
                payload.update(overrides)
                res, calls, written = self._run_send(payload, launch_rc=rc, no_flash=True, text_tag=label)
                self.assertEqual(calls, ["bg-send", "launch-app"], (label, calls))
                self.assertEqual(written, [], label)
                self.assertEqual(res["status"], "deferred_no_flash", (label, res))
                self.assertEqual(res["deliveryState"], "deferred", (label, res))
                self.assertEqual(res["detail"], "cold_start_focus_stolen_no_flash", (label, res))
                self.assertEqual(res["receiptDetail"], "cold_start_focus_stolen_no_flash", (label, res))
                self.assertIs(res.get("focusStolen"), True, (label, res))
                self.assertFalse(res["autoResendAllowed"], (label, res))
                self.assertFalse(res["submitObserved"], (label, res))
                self.assertFalse(res["receiptVerified"], (label, res))

    def test_r13_contradictory_launch_metadata_and_proof_blocked(self) -> None:
        """新冷启声称启动前即在前台、launched/alreadyRunning 矛盾、pid=True、windowCount=0、action 错配、rc/ok 或 detail 矛盾：全部拦截且禁自动重发。"""
        meta_cases: list[tuple[str, dict[str, Any], int, str]] = [
            (
                "new_launch_claims_frontmost_before_was_target",
                {"launched": True, "alreadyRunning": False, "frontmostBefore": "Antigravity", "frontmostAfter": "Antigravity"},
                0,
                "cold_start_failed:focus_evidence_unverified",
            ),
            (
                "both_launched_and_already_running_true",
                {"launched": True, "alreadyRunning": True},
                0,
                "cold_start_failed:contradictory_launch_state",
            ),
            (
                "non_bool_launched_int",
                {"launched": 1, "alreadyRunning": False},
                0,
                "cold_start_failed:contradictory_launch_state",
            ),
            (
                "pid_is_bool_true_subclass_of_int",
                {"pid": True},
                0,
                "cold_start_failed:missing_pid",
            ),
            (
                "zero_window_count_on_ok_ready",
                {"windowCount": 0},
                0,
                "cold_start_failed:invalid_window_count",
            ),
            (
                "wrong_action_name",
                {"action": "bg-send"},
                0,
                "cold_start_failed:invalid_action",
            ),
            (
                "nonzero_rc_with_ok_true",
                {},
                1,
                "cold_start_failed:contradictory_exit_code",
            ),
            (
                "ok_true_with_failure_detail",
                {"detail": "launch_failed:open_application_failed"},
                0,
                "cold_start_failed:launch_failed:open_application_failed",
            ),
            (
                "preflight_risk_contradicted_by_launched_true",
                {"ok": False, "composerReady": False, "launched": True, "detail": "preflight_cold_start_focus_risk_no_flash"},
                1,
                "cold_start_failed:preflight_cold_start_focus_risk_no_flash",
            ),
        ]
        for label, overrides, rc, expected_detail in meta_cases:
            with self.subTest(case=label):
                payload = self._base_launch_payload()
                payload.update(overrides)
                res, calls, written = self._run_send(payload, launch_rc=rc, no_flash=True, text_tag=label)
                self.assertEqual(calls, ["bg-send", "launch-app"], (label, calls))
                self.assertEqual(written, [], label)
                self.assertEqual(res["deliveryState"], "deferred", (label, res))
                self.assertEqual(res["receiptDetail"], expected_detail, (label, res))
                self.assertFalse(res["autoResendAllowed"], (label, res))
                self.assertFalse(res["submitObserved"], (label, res))
                self.assertFalse(res["receiptVerified"], (label, res))
                self.assertIsNot(res.get("focusStolen"), True, (label, res))

    def test_r13_positive_cases_and_non_strict_mode_preserved(self) -> None:
        """正例保护：热态唯一实收、严格布尔冷启正例、无关前景切换、拉起前风险退避与非严格模式冷启均保持预期。"""
        # 1) 严格热态唯一实收：已有窗口不冷启（0 launch-app），单次 bg-send 权威实收
        res_hot, calls_hot, written_hot = self._run_send(
            self._base_launch_payload(), no_flash=True, hot=True, text_tag="hot"
        )
        self.assertEqual(calls_hot, ["bg-send"])
        self.assertEqual(len(written_hot), 1)
        self.assertEqual(res_hot["deliveryState"], "delivered_verified")
        self.assertTrue(res_hot["receiptVerified"])
        self.assertFalse(res_hot["autoResendAllowed"])

        # 2) 完整严格布尔 focusStolen=False & activationObserved=False 的非风险宿主冷启动成功并写入 1 次
        res_cold, calls_cold, written_cold = self._run_send(
            self._base_launch_payload(), no_flash=True, hot=False, text_tag="cold_ok"
        )
        self.assertEqual(calls_cold, ["bg-send", "launch-app", "bg-send"])
        self.assertEqual(len(written_cold), 1)
        self.assertEqual(res_cold["deliveryState"], "delivered_verified")
        self.assertTrue(res_cold["receiptVerified"])
        self.assertIs(res_cold.get("focusStolen"), False)

        # 3) 用户在冷启动期间手动切到无关 App（Finder），目标未夺焦且双布尔严格 False -> 允许放行
        unrelated_switch = self._base_launch_payload()
        unrelated_switch["frontmostAfter"] = "Finder"
        res_unrel, calls_unrel, written_unrel = self._run_send(
            unrelated_switch, no_flash=True, hot=False, text_tag="unrelated_switch"
        )
        self.assertEqual(calls_unrel, ["bg-send", "launch-app", "bg-send"])
        self.assertEqual(len(written_unrel), 1)
        self.assertTrue(res_unrel["receiptVerified"])
        self.assertIs(res_unrel.get("focusStolen"), False)

        # 4) preflight_cold_start_focus_risk_no_flash 拉起前安全退避
        preflight = self._base_launch_payload()
        preflight.update(
            ok=False,
            pid=None,
            launched=False,
            alreadyRunning=False,
            windowCount=0,
            composerReady=False,
            focusStolen=False,
            activationObserved=False,
            detail="preflight_cold_start_focus_risk_no_flash",
            guidance="Antigravity 未运行：打包版冷启动会自激活，已在拉起前退避。",
        )
        res_pre, calls_pre, written_pre = self._run_send(
            preflight, launch_rc=1, no_flash=True, text_tag="preflight_risk"
        )
        self.assertEqual(calls_pre, ["bg-send", "launch-app"])
        self.assertEqual(written_pre, [])
        self.assertEqual(res_pre["deliveryState"], "deferred")
        self.assertEqual(res_pre["detail"], "preflight_cold_start_focus_risk_no_flash")
        self.assertEqual(res_pre["receiptDetail"], "preflight_cold_start_focus_risk_no_flash")
        self.assertIs(res_pre.get("focusStolen"), False)
        self.assertFalse(res_pre["autoResendAllowed"])
        self.assertFalse(res_pre["submitObserved"])
        self.assertFalse(res_pre["receiptVerified"])

        # 5) 非严格模式（noFlash=False）保留既有冷启动能力（即使冷启阶段自激活抢了前台也允许完成投递）
        non_strict = self._base_launch_payload()
        non_strict.update(focusStolen=True, activationObserved=True, frontmostAfter="Antigravity")
        res_ns, calls_ns, written_ns = self._run_send(
            non_strict, no_flash=False, hot=False, text_tag="non_strict_self_activate", via_mcp=False
        )
        self.assertEqual(calls_ns, ["bg-send", "launch-app", "bg-send"])
        self.assertEqual(len(written_ns), 1)
        self.assertEqual(res_ns["deliveryState"], "delivered_verified")
        self.assertTrue(res_ns["receiptVerified"])
        self.assertIs(res_ns.get("focusStolen"), True)

    def test_r13_unverified_cold_start_task_wake_retry_stays_deferred_and_no_external_claim(self) -> None:
        """回传任务遇到 cold_start_failed:focus_evidence_unverified 后，wake_retry 保持 deferred 且 0 重发、0 误认领外部同文。"""
        prep = bus.prepare(
            self.caller_spec,
            self.target_spec,
            "回传冷启动未核实保护测试",
            wake_mode="app",
            return_via="wake",
            no_flash=True,
        )
        tid = prep["task"]
        tdir = bus.task_folder(tid)
        tfile = tdir / "task.json"
        trec = json.loads(tfile.read_text(encoding="utf-8"))
        wake_body = f"【Synapse 完成】agy:{tid[:8]} 已完成"
        incomplete_cold = self._base_launch_payload()
        incomplete_cold.pop("activationObserved")
        trec.update({
            "status": "deferred_no_flash",
            "event": "stop",
            "binding": {"anchor": 1, "transcript": str(self.tpath)},
            "replySequence": 2,
            "executionCompletedAt": int(time.time()),
            "deliveryState": "deferred",
            "deliveryPhase": "deferred_pre_send",
            "wakeChannel": "app",
            "detail": "cold_start_failed:focus_evidence_unverified",
            "receiptDetail": "cold_start_failed:focus_evidence_unverified",
            "focusStolen": None,
            "coldStart": incomplete_cold,
            "autoResendAllowed": False,
            "submitObserved": False,
            "receiptVerified": False,
            "lastWakeMessage": wake_body,
        })
        tfile.write_text(json.dumps(trec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        # 外部向发起端 Codex 会话写入同文，验证 wake_retry 绝不误认领且绝不触发二次唤醒
        rollout = self.codex_home / "sessions" / f"rollout-{self.caller_session}.jsonl"
        with rollout.open("a", encoding="utf-8") as rf:
            rf.write(json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": wake_body}}) + "\n")

        with mock.patch.object(adapters, "wake_caller", side_effect=AssertionError("unverified_focus_must_not_resend")):
            wr = bus.wake_retry(tid)
        self.assertEqual(wr["deliveryState"], "deferred")
        self.assertEqual(wr["receiptDetail"], "cold_start_failed:focus_evidence_unverified")
        self.assertFalse(wr["autoResendAllowed"])
        self.assertFalse(wr["receiptVerified"])
        self.assertIsNone(wr.get("focusStolen"))

    def test_r14_failed_cold_start_unverified_focus_blocks_retry_while_complete_failure_and_preflight_preserved(self) -> None:
        """严格模式失败回执缺焦点证据（failure_missing 等）禁止自动重发且不谎报未夺焦；合法完整失败与预检保持原语义。"""
        # 1) failure_missing 及其焦点缺失/非布尔/非对称前台变体
        unverified_failure_variants: list[tuple[str, dict[str, Any], list[str]]] = [
            ("failure_missing_activation", {"ok": False, "composerReady": False, "detail": "launch_composer_timeout"}, ["activationObserved"]),
            ("failure_missing_focus_stolen", {"ok": False, "composerReady": False, "detail": "launch_composer_timeout"}, ["focusStolen"]),
            ("failure_missing_both", {"ok": False, "composerReady": False, "detail": "launch_composer_timeout"}, ["focusStolen", "activationObserved"]),
            ("failure_non_bool_activation_none", {"ok": False, "composerReady": False, "detail": "launch_composer_timeout", "activationObserved": None}, []),
            ("failure_non_bool_activation_str", {"ok": False, "composerReady": False, "detail": "launch_composer_timeout", "activationObserved": "false"}, []),
            ("failure_non_bool_activation_zero", {"ok": False, "composerReady": False, "detail": "launch_composer_timeout", "activationObserved": 0}, []),
            ("failure_asymmetric_frontmost", {"ok": False, "composerReady": False, "detail": "launch_composer_timeout"}, ["frontmostAfter"]),
            (
                "failure_already_running_missing_activation",
                {
                    "ok": False,
                    "launched": False,
                    "alreadyRunning": True,
                    "composerReady": False,
                    "detail": "already_running_composer_not_ready:no_composer_found",
                },
                ["activationObserved"],
            ),
        ]
        for label, overrides, drop_keys in unverified_failure_variants:
            with self.subTest(case=label):
                payload = self._base_launch_payload()
                payload.update(overrides)
                for k in drop_keys:
                    payload.pop(k, None)
                res, calls, written = self._run_send(payload, launch_rc=1, no_flash=True, text_tag=label)
                self.assertEqual(calls, ["bg-send", "launch-app"], (label, calls))
                self.assertEqual(written, [], label)
                self.assertEqual(res["status"], "deferred_no_flash", (label, res))
                self.assertEqual(res["deliveryState"], "deferred", (label, res))
                self.assertIsNone(res.get("focusStolen"), (label, res))
                self.assertFalse(res["autoResendAllowed"], (label, res))
                self.assertFalse(res["submitObserved"], (label, res))
                self.assertFalse(res["receiptVerified"], (label, res))
                self.assertIn("focus_evidence_unverified", str(res["receiptDetail"]), (label, res))
                self.assertNotIn("focus_stolen", str(res["receiptDetail"]), (label, res))
                self.assertFalse(bus._legacy_task_allows_resend(res), (label, res))

        # 2) 合法完整失败回执（双布尔严格 False + 完整前后前台）：保留可重试与 focusStolen=False 原语义
        complete_failure = self._base_launch_payload()
        complete_failure.update(ok=False, composerReady=False, detail="launch_composer_timeout")
        res_ok_fail, calls_ok_fail, written_ok_fail = self._run_send(
            complete_failure, launch_rc=1, no_flash=True, text_tag="complete_failure"
        )
        self.assertEqual(calls_ok_fail, ["bg-send", "launch-app"])
        self.assertEqual(written_ok_fail, [])
        self.assertEqual(res_ok_fail["deliveryState"], "deferred")
        self.assertEqual(res_ok_fail["receiptDetail"], "cold_start_failed:launch_composer_timeout")
        self.assertIs(res_ok_fail.get("focusStolen"), False)
        self.assertTrue(res_ok_fail["autoResendAllowed"])
        self.assertFalse(res_ok_fail["receiptVerified"])

        # 3) 预检退避：完整预检保留 focusStolen=False；缺 activationObserved 的预检不谎报 False 且仍禁止重试
        preflight_missing = self._base_launch_payload()
        preflight_missing.update(
            ok=False,
            pid=None,
            launched=False,
            alreadyRunning=False,
            windowCount=0,
            composerReady=False,
            detail="preflight_cold_start_focus_risk_no_flash",
        )
        preflight_missing.pop("activationObserved")
        res_pre_miss, calls_pre_miss, written_pre_miss = self._run_send(
            preflight_missing, launch_rc=1, no_flash=True, text_tag="preflight_missing_act"
        )
        self.assertEqual(calls_pre_miss, ["bg-send", "launch-app"])
        self.assertEqual(written_pre_miss, [])
        self.assertEqual(res_pre_miss["receiptDetail"], "preflight_cold_start_focus_risk_no_flash")
        self.assertIsNone(res_pre_miss.get("focusStolen"))
        self.assertFalse(res_pre_miss["autoResendAllowed"])

    def test_r14_builtin_host_bundle_identity_strict_guards_and_custom_host_preservation(self) -> None:
        """已知内置宿主严格成功冷启必须按请求宿主核对权威 BundleId；保留自定义非内置宿主、完整正例与非严格模式。"""
        # 1) 已知内置宿主 Antigravity：both_same_other_app / both_missing / 空值 / 单缺 expectedBundleId 均在二次 bg-send 前停止并禁重试
        bad_identity_cases: list[tuple[str, dict[str, Any], list[str], Any]] = [
            (
                "both_same_other_app",
                {"expectedBundleId": "org.fixture.other", "observedBundleId": "org.fixture.other"},
                [],
                False,
            ),
            ("both_missing", {}, ["expectedBundleId", "observedBundleId"], False),
            ("both_empty", {"expectedBundleId": "", "observedBundleId": ""}, [], False),
            ("both_whitespace", {"expectedBundleId": "   ", "observedBundleId": "   "}, [], False),
            ("missing_expected_only", {}, ["expectedBundleId"], False),
            ("empty_expected_only", {"expectedBundleId": ""}, [], False),
            (
                "missing_expected_wrong_observed",
                {"observedBundleId": "org.fixture.other"},
                ["expectedBundleId"],
                False,
            ),
            (
                "both_missing_and_missing_activation",
                {},
                ["expectedBundleId", "observedBundleId", "activationObserved"],
                None,
            ),
            ("non_string_expected_bundle", {"expectedBundleId": None}, [], False),
            ("non_string_observed_bundle", {"observedBundleId": 123}, [], False),
        ]
        for label, overrides, drop_keys, expected_focus in bad_identity_cases:
            with self.subTest(case=label):
                payload = self._base_launch_payload()
                payload.update(overrides)
                for k in drop_keys:
                    payload.pop(k, None)
                res, calls, written = self._run_send(payload, no_flash=True, text_tag=label)
                self.assertEqual(calls, ["bg-send", "launch-app"], (label, calls))
                self.assertEqual(written, [], label)
                self.assertEqual(res["status"], "deferred_no_flash", (label, res))
                self.assertEqual(res["deliveryState"], "deferred", (label, res))
                self.assertEqual(res["detail"], "cold_start_failed:bundle_mismatch", (label, res))
                self.assertEqual(res["receiptDetail"], "cold_start_failed:bundle_mismatch", (label, res))
                self.assertFalse(res["autoResendAllowed"], (label, res))
                self.assertFalse(res["submitObserved"], (label, res))
                self.assertFalse(res["receiptVerified"], (label, res))
                if expected_focus is None:
                    self.assertIsNone(res.get("focusStolen"), (label, res))
                else:
                    self.assertIs(res.get("focusStolen"), expected_focus, (label, res))

        # 1b) 双 ID 缺失但 frontmostAfter 切到内置宿主权威 BundleId -> 仍应识别为确实抢焦
        steal_by_builtin_bid = self._base_launch_payload()
        steal_by_builtin_bid.pop("expectedBundleId")
        steal_by_builtin_bid.pop("observedBundleId")
        steal_by_builtin_bid["frontmostAfter"] = "com.google.antigravity"
        res_sbid, calls_sbid, written_sbid = self._run_send(
            steal_by_builtin_bid, no_flash=True, text_tag="steal_by_builtin_bid"
        )
        self.assertEqual(calls_sbid, ["bg-send", "launch-app"])
        self.assertEqual(written_sbid, [])
        self.assertEqual(res_sbid["receiptDetail"], "cold_start_focus_stolen_no_flash")
        self.assertIs(res_sbid.get("focusStolen"), True)
        self.assertFalse(res_sbid["autoResendAllowed"])

        # 1c) 大小写不敏感的正确内置 BundleId 正例 -> 放行一次并权威实收
        case_ok = self._base_launch_payload()
        case_ok.update(expectedBundleId="COM.GOOGLE.ANTIGRAVITY", observedBundleId="com.google.antigravity")
        res_case, calls_case, written_case = self._run_send(case_ok, no_flash=True, text_tag="builtin_case_ok")
        self.assertEqual(calls_case, ["bg-send", "launch-app", "bg-send"])
        self.assertEqual(len(written_case), 1)
        self.assertTrue(res_case["receiptVerified"])
        self.assertIs(res_case.get("focusStolen"), False)

        # 2) 其他已知内置宿主（ZCode -> dev.zcode.app）同样强制按请求宿主核对
        cfg = cfg_mod.load_config()
        cfg["agentApps"]["agy"] = "ZCode"
        cfg_mod.save_config(cfg)
        zc_wrong = self._base_launch_payload()
        zc_wrong.update(app="ZCode", expectedBundleId="org.fixture.other", observedBundleId="org.fixture.other")
        res_zc_bad, calls_zc_bad, written_zc_bad = self._run_send(
            zc_wrong, no_flash=True, app_name="ZCode", text_tag="zcode_both_other"
        )
        self.assertEqual(calls_zc_bad, ["bg-send", "launch-app"])
        self.assertEqual(written_zc_bad, [])
        self.assertEqual(res_zc_bad["receiptDetail"], "cold_start_failed:bundle_mismatch")
        self.assertFalse(res_zc_bad["autoResendAllowed"])

        zc_ok = self._base_launch_payload()
        zc_ok.update(app="ZCode", expectedBundleId="dev.zcode.app", observedBundleId="dev.zcode.app")
        res_zc_ok, calls_zc_ok, written_zc_ok = self._run_send(
            zc_ok, no_flash=True, app_name="ZCode", text_tag="zcode_ok"
        )
        self.assertEqual(calls_zc_ok, ["bg-send", "launch-app", "bg-send"])
        self.assertEqual(len(written_zc_ok), 1)
        self.assertTrue(res_zc_ok["receiptVerified"])

        # 3) 非内置自定义宿主（MyCustomAgentHost）：
        #    (a) 严格模式双布尔 False + 无双 ID 允许放行；
        #    (b) 自带一致自定义双 ID 允许放行；
        #    (c) 响应内双 ID 自相矛盾仍拦 bundle_mismatch；
        #    (d) 严格模式缺 activationObserved 仍拦 focus_evidence_unverified
        cfg["agentApps"]["agy"] = "MyCustomAgentHost"
        cfg_mod.save_config(cfg)
        custom_no_bid = self._base_launch_payload()
        custom_no_bid["app"] = "MyCustomAgentHost"
        custom_no_bid.pop("expectedBundleId")
        custom_no_bid.pop("observedBundleId")
        res_cust_ok, calls_cust_ok, written_cust_ok = self._run_send(
            custom_no_bid, no_flash=True, app_name="MyCustomAgentHost", text_tag="custom_no_bid"
        )
        self.assertEqual(calls_cust_ok, ["bg-send", "launch-app", "bg-send"])
        self.assertEqual(len(written_cust_ok), 1)
        self.assertTrue(res_cust_ok["receiptVerified"])
        self.assertIs(res_cust_ok.get("focusStolen"), False)

        custom_with_bid = dict(custom_no_bid, expectedBundleId="org.custom.host", observedBundleId="org.custom.host")
        res_cust_bid, calls_cust_bid, written_cust_bid = self._run_send(
            custom_with_bid, no_flash=True, app_name="MyCustomAgentHost", text_tag="custom_with_bid"
        )
        self.assertEqual(calls_cust_bid, ["bg-send", "launch-app", "bg-send"])
        self.assertEqual(len(written_cust_bid), 1)
        self.assertTrue(res_cust_bid["receiptVerified"])

        custom_conflict = dict(custom_no_bid, expectedBundleId="org.custom.host", observedBundleId="org.other.host")
        res_cust_bad, calls_cust_bad, written_cust_bad = self._run_send(
            custom_conflict, no_flash=True, app_name="MyCustomAgentHost", text_tag="custom_conflict_bid"
        )
        self.assertEqual(calls_cust_bad, ["bg-send", "launch-app"])
        self.assertEqual(written_cust_bad, [])
        self.assertEqual(res_cust_bad["receiptDetail"], "cold_start_failed:bundle_mismatch")
        self.assertFalse(res_cust_bad["autoResendAllowed"])

        custom_missing_act = dict(custom_no_bid)
        custom_missing_act.pop("activationObserved")
        res_cust_act, calls_cust_act, written_cust_act = self._run_send(
            custom_missing_act, no_flash=True, app_name="MyCustomAgentHost", text_tag="custom_missing_act"
        )
        self.assertEqual(calls_cust_act, ["bg-send", "launch-app"])
        self.assertEqual(written_cust_act, [])
        self.assertEqual(res_cust_act["receiptDetail"], "cold_start_failed:focus_evidence_unverified")
        self.assertIsNone(res_cust_act.get("focusStolen"))
        self.assertFalse(res_cust_act["autoResendAllowed"])

        # 4) 恢复内置宿主 Antigravity，核验非严格模式（noFlash=False）：
        #    无双 ID 保留兼容正例，但明确指向其他错误宿主（both_same_other_app）依然禁止投递
        cfg["agentApps"]["agy"] = "Antigravity"
        cfg_mod.save_config(cfg)
        ns_both_missing = self._base_launch_payload()
        ns_both_missing.pop("expectedBundleId")
        ns_both_missing.pop("observedBundleId")
        res_ns_miss, calls_ns_miss, written_ns_miss = self._run_send(
            ns_both_missing, no_flash=False, text_tag="non_strict_both_missing", via_mcp=False
        )
        self.assertEqual(calls_ns_miss, ["bg-send", "launch-app", "bg-send"])
        self.assertEqual(len(written_ns_miss), 1)
        self.assertTrue(res_ns_miss["receiptVerified"])

        ns_other_app = self._base_launch_payload()
        ns_other_app.update(expectedBundleId="org.fixture.other", observedBundleId="org.fixture.other")
        res_ns_bad, calls_ns_bad, written_ns_bad = self._run_send(
            ns_other_app, no_flash=False, text_tag="non_strict_both_other", via_mcp=False
        )
        self.assertEqual(calls_ns_bad, ["bg-send", "launch-app"])
        self.assertEqual(written_ns_bad, [])
        self.assertEqual(res_ns_bad["receiptDetail"], "cold_start_failed:bundle_mismatch")
        self.assertFalse(res_ns_bad["autoResendAllowed"])


if __name__ == "__main__":
    unittest.main()
